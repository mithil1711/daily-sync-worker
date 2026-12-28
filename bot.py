import argparse
import json
import os
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
import requests

# ==========================================
# CONFIGURATION (Loaded from GitHub Secrets & Variables)
# ==========================================
def get_int_env(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        print(f"[CONFIG WARNING] Invalid integer for {name}='{raw}'; using default {default}.")
        return default


API_TOKEN = os.environ["CR_API_TOKEN"]
WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
CLAN_TAG = os.environ["CLAN_TAG"].strip().upper()
if not CLAN_TAG.startswith("#"):
    CLAN_TAG = "#" + CLAN_TAG
ADMIN_ROLE_ID = os.environ.get("ADMIN_ROLE_ID", "").strip()

KICK_THRESHOLD = get_int_env("KICK_THRESHOLD", 900)
SAFE_THRESHOLD = get_int_env("SAFE_THRESHOLD", 1800)
ELDER_SAFE_THRESHOLD = get_int_env("ELDER_SAFE_THRESHOLD", 2400)
MAX_WAR_MEDALS = 3600
BUFFER_MINUTES = 45
LOGIN_COOLDOWN_MINUTES = 14
EOW_FRESHNESS_HOURS = 48
EXIT_HISTORY_MAX_DAYS = 14
PREV_DAY_KICK_WINDOW_HOURS = 18
MINI_REMINDER_INITIAL_HOURS = 2
MINI_REMINDER_REPEAT_HOURS = 6
APPEALS_CHANNEL_NAME = "#missed-war-appeals"
WAR_PERIOD_TYPES = ("warDay", "colosseum")
WAR_BATTLE_TYPES = ("riverRacePvP", "riverRaceDuel", "riverRaceDuelColosseum", "boatBattle")
VALID_SOCIAL_STATUSES = {
    "none": "None",
    "discord": "Discord",
    "instagram": "Instagram",
    "both": "Both",
}

BASE_URL = "https://proxy.royaleapi.dev/v1"
HEADERS = {"Authorization": f"Bearer {API_TOKEN}", "Accept": "application/json"}
IST = timezone(timedelta(hours=5, minutes=30))

DATA_DIR = "data"
ROSTER_FILE = os.path.join(DATA_DIR, "roster.json")
WAR_STATE_FILE = os.path.join(DATA_DIR, "war_state.json")
SOCIALS_FILE = os.path.join(DATA_DIR, "socials.json")
DEPARTED_FILE = os.path.join(DATA_DIR, "departed.json")
EXIT_HISTORY_FILE = os.path.join(DATA_DIR, "exit_history.json")
MINIS_FILE = os.path.join(DATA_DIR, "minis.json")

os.makedirs(DATA_DIR, exist_ok=True)


# ==========================================
# HELPERS
# ==========================================
def load_json(path, default):
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def normalize_tag(tag):
    clean = (tag or "").strip().upper()
    if clean and not clean.startswith("#"):
        clean = "#" + clean
    return clean


def load_minis(war_state=None):
    """Load read-only mini account allowlist from data/minis.json as {#TAG: label}."""
    if not os.path.exists(MINIS_FILE):
        if war_state is not None:
            war_state.pop("minis_json_error_alerted", None)
        return {}
    try:
        with open(MINIS_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError) as exc:
        print(f"[CONFIG WARNING] Failed to parse {MINIS_FILE}: {exc}")
        if war_state is not None and not war_state.get("minis_json_error_alerted"):
            send_discord_embed(
                title="⚠️ Invalid data/minis.json",
                description=(
                    f"Could not parse `{MINIS_FILE}` (`{exc}`).\n"
                    f"Fix the JSON formatting (e.g. missing quote or trailing comma) so mini accounts are ignored properly."
                ),
                color=0xE67E22,
                ping=False,
            )
            war_state["minis_json_error_alerted"] = True
        return {}

    minis = {}
    if isinstance(raw, dict):
        for raw_tag, label in raw.items():
            if not isinstance(raw_tag, str) or raw_tag.strip().startswith("_"):
                continue
            norm = normalize_tag(raw_tag)
            if norm:
                minis[norm] = str(label).strip() if label is not None else ""
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                norm = normalize_tag(item)
                if norm:
                    minis[norm] = ""
    else:
        print(f"[CONFIG WARNING] {MINIS_FILE} must be a JSON object or list.")
        return {}

    if war_state is not None:
        war_state.pop("minis_json_error_alerted", None)
    return minis


def fmt_elapsed_duration(delta):
    total_mins = max(0, int(delta.total_seconds() // 60))
    hrs, mins = divmod(total_mins, 60)
    if hrs > 0:
        return f"{hrs}h {mins:02d}m"
    return f"{mins}m"


def cleanup_minis_from_state(minis, roster, departed, exit_history, war_state):
    """Silently remove any newly-listed mini tags from tracked state so no false alerts fire."""
    if not minis:
        return
    excused = war_state.get("excused_players")
    preapproved = war_state.get("preapproved_joiners")
    for m_tag in minis:
        roster.pop(m_tag, None)
        departed.pop(m_tag, None)
        exit_history.pop(m_tag, None)
        if isinstance(excused, dict):
            excused.pop(m_tag, None)
        if isinstance(preapproved, dict):
            preapproved.pop(m_tag, None)
        remove_from_kick_lists(war_state, m_tag, remove_mid_war=True, remove_50_50=True)
    if isinstance(excused, dict) and not excused:
        war_state.pop("excused_players", None)


def build_active_minis_list(live_items, minis, war_state):
    """Return sorted list of listed mini accounts currently inside the clan."""
    if not minis:
        return []
    active_map = (war_state or {}).get("active_minis") or {}
    found = []
    for m in live_items or []:
        m_tag = m.get("tag")
        if m_tag in minis:
            joined_at = (active_map.get(m_tag) or {}).get("joined_at")
            joined_dt = parse_cr_time(joined_at)
            found.append({
                "tag": m_tag,
                "name": m.get("name", m_tag),
                "role": format_role(m.get("role", "member")),
                "label": minis.get(m_tag, ""),
                "joined_at": joined_at,
                "joined_ts": joined_dt.timestamp() if joined_dt else float("inf"),
            })
    found.sort(key=lambda x: (x["joined_ts"], x["name"].lower()))
    return found


def track_and_remind_minis(
    active_mini_members,
    minis,
    war_state,
    now_ist,
    total_live_count,
    curr_period_type,
    decks_today_map,
):
    """Track active minis silently; ping after 2h in clan and repeat every 6h until they leave."""
    now_ist_str = now_ist.isoformat(timespec="seconds")
    active_minis = war_state.setdefault("active_minis", {})

    # Silently clear minis that have left the clan
    for tag in list(active_minis.keys()):
        if tag not in active_mini_members:
            del active_minis[tag]

    for tag, m in active_mini_members.items():
        if tag not in active_minis:
            active_minis[tag] = {
                "name": m["name"],
                "joined_at": now_ist_str,
                "last_reminded_at": None,
                "reminder_count": 0,
            }
            continue

        entry = active_minis[tag]
        entry["name"] = m["name"]
        joined_dt = parse_cr_time(entry.get("joined_at")) or now_ist
        elapsed = now_ist - joined_dt
        last_rem_dt = parse_cr_time(entry.get("last_reminded_at"))

        should_remind = False
        if last_rem_dt is None:
            should_remind = elapsed >= timedelta(hours=MINI_REMINDER_INITIAL_HOURS)
        else:
            should_remind = (now_ist - last_rem_dt) >= timedelta(hours=MINI_REMINDER_REPEAT_HOURS)

        if should_remind:
            rem_count = int(entry.get("reminder_count") or 0) + 1
            label = minis.get(tag, "")
            role_str = format_role(m.get("role", "member"))
            lines = [f"**Mini Account:** {m['name']} ({role_str}) (`{tag}`)"]
            if label:
                lines.append(f"**Owner / Note:** {label}")
            lines.append(f"**In Clan For:** **{fmt_elapsed_duration(elapsed)}** *(joined {fmt_ist_date(joined_dt)})*")
            lines.append(f"**Clan Count:** **{total_live_count}/50**")
            if curr_period_type in WAR_PERIOD_TYPES:
                lines.append(f"**Today's War Decks:** **{decks_today_map.get(tag, 0)}/4**")
            lines.append(
                f"👉 Forgot to leave? Please remove this mini account when done "
                f"*(repeats every {MINI_REMINDER_REPEAT_HOURS}h until removed)*."
            )
            title = (
                f"🤖 Mini Account Still in Clan: {m['name']}"
                if rem_count == 1
                else f"🤖 Mini Account Still in Clan (Reminder #{rem_count}): {m['name']}"
            )
            send_discord_embed(
                title=title,
                description="\n".join(lines),
                color=0x9B59B6,
                ping=True,
            )
            entry["last_reminded_at"] = now_ist_str
            entry["reminder_count"] = rem_count

    if not active_minis:
        war_state.pop("active_minis", None)


def api_get(endpoint, retries=2, return_status=False):
    url = f"{BASE_URL}{endpoint}"
    last_status = 0
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=20)
            last_status = resp.status_code
            if resp.status_code == 200:
                data = resp.json()
                return (200, data) if return_status else data
            print(f"[API ERROR] {resp.status_code} on {endpoint} (attempt {attempt}/{retries}): {resp.text[:150]}")
            if resp.status_code not in (429, 500, 502, 503, 504):
                return (resp.status_code, None) if return_status else None
        except (requests.RequestException, ValueError) as exc:
            last_status = 0
            print(f"[API NETWORK ERROR] on {endpoint} (attempt {attempt}/{retries}): {exc}")
        if attempt < retries:
            time.sleep(2 * attempt)
    return (last_status, None) if return_status else None


def encode_tag(tag):
    return urllib.parse.quote(tag.strip().upper())


def parse_cr_time(ts_str):
    """Parse Supercell UTC timestamp or saved ISO string and return an IST datetime."""
    if not ts_str:
        return None
    try:
        if "-" in ts_str:
            return datetime.fromisoformat(ts_str).astimezone(IST)
        dt_utc = datetime.strptime(ts_str[:15], "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
        return dt_utc.astimezone(IST)
    except ValueError as exc:
        print(f"[TIME PARSE ERROR] Invalid timestamp '{ts_str}': {exc}")
        return None


def to_ist_iso(ts_str):
    dt = parse_cr_time(ts_str)
    return dt.isoformat(timespec="seconds") if dt else None


def fmt_ist(dt):
    return dt.astimezone(IST).strftime("%I:%M %p IST")


def fmt_ist_date(dt):
    return dt.astimezone(IST).strftime("%b %d, %I:%M %p IST")


def format_role(role):
    return {
        "leader": "Leader",
        "coLeader": "Co-Leader",
        "elder": "Elder",
        "member": "Member",
    }.get(role, role.capitalize())


def parse_ymd(ymd_str):
    if not ymd_str:
        return None
    try:
        return datetime.strptime(ymd_str.strip()[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def fmt_war_week_label(thu_date_or_str):
    d = parse_ymd(thu_date_or_str) if isinstance(thu_date_or_str, str) else thu_date_or_str
    if not d:
        return str(thu_date_or_str or "Unknown")
    mon = d + timedelta(days=4)
    return f"{d.strftime('%b %d')} – {mon.strftime('%b %d')}"


def get_current_cycle_thursday(war_state, now_ist):
    """Return the Thursday date (date obj) of the ongoing war cycle (upcoming Thu in training, active Thu in war)."""
    p_type = (war_state or {}).get("period_type")
    if p_type in WAR_PERIOD_TYPES:
        ws = parse_cr_time((war_state or {}).get("war_week_start_ist"))
        if ws:
            days_since_thu = (ws.weekday() - 3) % 7
            return ws.date() - timedelta(days=days_since_thu)
        days_since_thu = (now_ist.weekday() - 3) % 7
        return now_ist.date() - timedelta(days=days_since_thu)
    days_until_thu = (3 - now_ist.weekday()) % 7
    return now_ist.date() + timedelta(days=days_until_thu)


def get_player_team_entry(battle, player_tag=None):
    """Return the queried player's own entry from battle['team'] (safe for 2v2 where player may be at team[1])."""
    if not isinstance(battle, dict):
        return None
    team = battle.get("team")
    if not isinstance(team, list) or not team:
        return None
    if player_tag:
        target = normalize_tag(player_tag)
        for entry in team:
            if isinstance(entry, dict) and normalize_tag(entry.get("tag")) == target:
                return entry
        if len(team) == 1 and isinstance(team[0], dict) and not team[0].get("tag"):
            return team[0]
        return None
    return team[0] if isinstance(team[0], dict) else None


def filter_valid_battles(battles, player_tag=None):
    """Skip empty or malformed Supercell battlelog entries and return (valid_battles, skipped_count)."""
    if not isinstance(battles, list):
        return [], 0
    valid = []
    skipped = 0
    for b in battles:
        if get_player_team_entry(b, player_tag) is None:
            skipped += 1
            continue
        valid.append(b)
    return valid, skipped


def is_early_war_finished(war_state):
    """Return True if the current normal warDay week already finished early on Day 3."""
    if not war_state:
        return False
    early_sec = war_state.get("early_eow_section")
    curr_sec = war_state.get("section_index")
    return (
        early_sec is not None
        and curr_sec is not None
        and early_sec == curr_sec
        and war_state.get("period_type") == "warDay"
    )


def get_active_mid_war_kicks(war_state):
    """Return set of player tags currently on the active war week's EOD suggested mid-war kick list."""
    entry = (war_state or {}).get("mid_war_suggested_kicks")
    if not isinstance(entry, dict):
        return set()
    curr_sec = (war_state or {}).get("section_index")
    if (
        curr_sec is not None
        and entry.get("section_index") is not None
        and entry.get("section_index") != curr_sec
    ):
        return set()
    return set(entry.get("tags") or [])


def get_active_50_50_kicks(war_state):
    """Return set of player tags currently marked as the #1 50/50 recommended kick."""
    tags = (war_state or {}).get("last_50_50_kicks")
    if isinstance(tags, list):
        return set(tags)
    return set()


def remove_from_kick_lists(war_state, tag, remove_mid_war=False, remove_50_50=False):
    """Remove a player tag from tracked mid-war and/or 50/50 kick lists. Returns True if modified."""
    changed = False
    if remove_mid_war:
        mw = war_state.get("mid_war_suggested_kicks")
        if isinstance(mw, dict):
            tags = mw.get("tags") or []
            if tag in tags:
                new_tags = [t for t in tags if t != tag]
                if new_tags:
                    mw["tags"] = new_tags
                else:
                    war_state.pop("mid_war_suggested_kicks", None)
                changed = True
    if remove_50_50:
        kicks_50 = war_state.get("last_50_50_kicks")
        if isinstance(kicks_50, list) and tag in kicks_50:
            new_kicks = [t for t in kicks_50 if t != tag]
            if new_kicks:
                war_state["last_50_50_kicks"] = new_kicks
            else:
                war_state.pop("last_50_50_kicks", None)
            changed = True
    return changed


def reconcile_pre_transition_stats(roster, race_resp, curr_period_type):
    """Reconcile final 0-14 min attacks/fame from race_resp before EOD or Day 3 early finish."""
    if curr_period_type not in WAR_PERIOD_TYPES:
        return
    for p in race_resp.get("clan", {}).get("participants", []):
        tag = p.get("tag")
        if tag not in roster:
            continue
        info = roster[tag]
        p_decks_used = p.get("decksUsed", 0)
        p_decks_today = p.get("decksUsedToday", 0)
        p_fame = p.get("fame", 0)
        t_decks = info.get("training_decks")
        if t_decks is not None:
            completed_battle_decks = max(0, p_decks_used - p_decks_today - t_decks)
            prev_days_decks = info.get("decks_prev_days", 0)
            inferred_day_decks = min(4, max(0, completed_battle_decks - prev_days_decks))
            info["decks_today"] = max(info.get("decks_today", 0), inferred_day_decks)
            info["decks_used"] = max(info.get("decks_used", 0), completed_battle_decks)
        if p_decks_today == 0:
            info["fame"] = max(info.get("fame", 0), p_fame)


def split_description(description, max_len=3800):
    if len(description) <= max_len:
        return [description]
    chunks = []
    current = []
    curr_len = 0
    for raw_line in description.split("\n"):
        sub_lines = [raw_line[i:i + max_len] for i in range(0, len(raw_line), max_len)] or [""]
        for line in sub_lines:
            line_len = len(line) + 1
            if current and curr_len + line_len > max_len:
                chunks.append("\n".join(current))
                current = [line]
                curr_len = line_len
            else:
                current.append(line)
                curr_len += line_len
    if current:
        chunks.append("\n".join(current))
    return chunks


def send_discord_embed(title, description, color, url=None, ping=True):
    if not WEBHOOK_URL:
        print(f"[DISCORD ERROR] DISCORD_WEBHOOK_URL is not set. Skipped embed: {title}")
        return

    chunks = split_description(description, max_len=3800)
    total = len(chunks)

    for idx, chunk in enumerate(chunks, start=1):
        part_title = f"{title} ({idx}/{total})" if total > 1 else title
        embed = {
            "title": part_title,
            "description": chunk[:4096],
            "color": color,
            "timestamp": datetime.now(IST).isoformat(timespec="seconds"),
        }
        if url and idx == 1:
            embed["url"] = url

        if ping and idx == 1 and ADMIN_ROLE_ID:
            content = f"<@&{ADMIN_ROLE_ID}> **{part_title}**"
            allowed_mentions = {"parse": ["roles"]}
        else:
            content = f"**{part_title}**"
            allowed_mentions = {"parse": []}

        payload = {
            "content": content,
            "embeds": [embed],
            "allowed_mentions": allowed_mentions,
        }

        for attempt in range(1, 4):
            try:
                resp = requests.post(WEBHOOK_URL, json=payload, timeout=15)
                if resp.status_code in (200, 204):
                    break
                if resp.status_code == 429:
                    retry_after = 2.0
                    try:
                        retry_after = float(resp.json().get("retry_after", 2.0))
                    except Exception:
                        pass
                    time.sleep(min(retry_after, 15.0) + 0.5)
                    continue
                print(f"[DISCORD ERROR] {resp.status_code} (attempt {attempt}/3): {resp.text[:150]}")
                if resp.status_code < 500:
                    break
            except requests.RequestException as exc:
                print(f"[DISCORD NETWORK ERROR] (attempt {attempt}/3): {exc}")
            if attempt < 3:
                time.sleep(2 * attempt)

        time.sleep(1)


def send_clan_setting_reminder(setting_mode, reason, ping=True):
    """Ping @Admin to toggle clan settings between Invite Only and Open."""
    if setting_mode == "Invite Only":
        title = "🔒 Clan Setting Reminder: Switch to Invite Only"
        color = 0xE67E22
    else:
        title = "🔓 Clan Setting Reminder: Switch to Open"
        color = 0x2ECC71

    send_discord_embed(
        title=title,
        description=reason,
        color=color,
        ping=ping,
    )


def get_social_badge(tag, socials):
    status = socials.get(tag, "None")
    mapping = {"Discord": "[DC]", "Instagram": "[IG]", "Both": "[DC+IG]", "None": "[None]"}
    return mapping.get(status, "[None]"), status != "None"


def sync_social_status(tag, socials, social_source="discord"):
    """Sync socials.json based on submission source ('discord' or 'instagram') without inflating IG-only members."""
    source = (social_source or "discord").strip().lower()
    curr_social = socials.get(tag, "None")
    if source == "instagram":
        if curr_social == "Discord":
            socials[tag] = "Both"
        elif curr_social not in ("Instagram", "Both"):
            socials[tag] = "Instagram"
    else:
        if curr_social == "Instagram":
            socials[tag] = "Both"
        elif curr_social not in ("Discord", "Both"):
            socials[tag] = "Discord"
    save_json(SOCIALS_FILE, socials)
    return get_social_badge(tag, socials)[0]


def get_social_vetting_note(in_social):
    if not in_social:
        return ""
    return (
        f"\n\n**💬 Social Member: Check whether they will be able to collect min {SAFE_THRESHOLD} medals "
        f"and approve if they agree irrespective of their status, and adjust their score if needed using `/score`.**"
    )


def get_social_priority(tag, socials):
    """Return (score_bonus, protection_tier): None=(0,0), IG=(50,1), DC=(100,2), Both=(100,3)."""
    status = socials.get(tag, "None")
    if status == "Both":
        return 100, 3
    if status == "Discord":
        return 100, 2
    if status == "Instagram":
        return 50, 1
    return 0, 0


def classify_score(score, kick_thresh=KICK_THRESHOLD, safe_thresh=SAFE_THRESHOLD):
    if score < kick_thresh:
        return "Red", "🔴 KICK", 0xE74C3C
    elif score < safe_thresh:
        return "Orange", "🟠 HOLD", 0xE67E22
    return "Green", "🟢 ACCEPT", 0x2ECC71


def purge_departed_before(departed, cutoff_dt):
    """Remove departed entries who left before cutoff_dt so pre-EOW leavers are re-vetted on rejoin."""
    if not cutoff_dt:
        return
    for tag in list(departed.keys()):
        left_dt = parse_cr_time(departed[tag].get("left_at"))
        if left_dt and left_dt < cutoff_dt:
            del departed[tag]


def clear_excuses_for_section(war_state, section_idx):
    """Remove excused_players entries belonging to a completed war section."""
    excused = war_state.get("excused_players")
    if not excused:
        return
    for t in list(excused.keys()):
        if excused[t].get("section_index") == section_idx:
            del excused[t]
    if not excused:
        war_state.pop("excused_players", None)


def activate_scheduled_excuses(war_state, now_ist):
    """Promote scheduled future-week excuses matching the ongoing war cycle into excused_players."""
    scheduled = war_state.get("scheduled_excuses")
    if not scheduled:
        return
    curr_thu = get_current_cycle_thursday(war_state, now_ist)
    curr_thu_str = curr_thu.isoformat()
    prev_thu = curr_thu - timedelta(days=7)
    curr_sec = war_state.get("section_index")

    for week_key in list(scheduled.keys()):
        wk_date = parse_ymd(week_key)
        if not wk_date or wk_date < prev_thu:
            del scheduled[week_key]
            continue
        if week_key == curr_thu_str:
            excused = war_state.setdefault("excused_players", {})
            for tag, entry in scheduled.pop(week_key).items():
                existing = set()
                if tag in excused and excused[tag].get("section_index") == curr_sec:
                    existing = set(excused[tag].get("days") or [])
                merged = sorted(existing | set(entry.get("days") or [1, 2, 3, 4]))
                excused[tag] = {
                    "days": merged,
                    "section_index": curr_sec,
                    "war_week": curr_thu_str,
                    "excused_at": entry.get("excused_at") or now_ist.isoformat(timespec="seconds"),
                }

    if not scheduled:
        war_state.pop("scheduled_excuses", None)


def build_live_roster_for_50_check(roster, members_resp, war_state, minis=None):
    """Build live roster for 50/50 check, excluding minis from Pending blockers while keeping true headcount."""
    if minis is None:
        minis = load_minis()
    live_items = (members_resp or {}).get("items") or []
    live_tags = {m["tag"] for m in live_items}
    live_roster = {t: info for t, info in roster.items() if t in live_tags and t not in minis}
    preapproved = (war_state or {}).get("preapproved_joiners") or {}
    for m in live_items:
        m_tag = m["tag"]
        if m_tag in minis:
            continue
        if m_tag not in live_roster:
            if m_tag in preapproved:
                pa_entry = preapproved[m_tag] or {}
                pa_status = pa_entry.get("status", "Green")
                pa_score = pa_entry.get("score")
                if pa_score is None:
                    pa_score = SAFE_THRESHOLD
                live_roster[m_tag] = {
                    "name": m.get("name", m_tag),
                    "role": m.get("role", "member"),
                    "status": pa_status,
                    "last_war_score": pa_score,
                }
            else:
                live_roster[m_tag] = {
                    "name": m.get("name", m_tag),
                    "role": m.get("role", "member"),
                    "status": "Pending",
                    "needs_vetting": True,
                }
    active_minis = build_active_minis_list(live_items, minis, war_state)
    return live_roster, len(live_tags), active_minis


# ==========================================
# READ-ONLY 2-WEEK EXIT HISTORY & EXIT ALERTS
# ==========================================
def build_exit_record(tag, info, war_state, now_ist, instant_detected=False):
    """Build a read-only exit snapshot with exact Battle Day reason, decks, and score."""
    p_type = (war_state or {}).get("period_type")
    curr_period_idx = (war_state or {}).get("period_index")
    curr_sec = (war_state or {}).get("section_index")
    early_done = is_early_war_finished(war_state)
    is_active_battle = p_type in WAR_PERIOD_TYPES and not early_done
    curr_day = (
        max(1, min(4, (curr_period_idx % 7) - 2))
        if (p_type in WAR_PERIOD_TYPES and curr_period_idx is not None)
        else 0
    )

    cycle_thu = get_current_cycle_thursday(war_state, now_ist)
    cycle_thu_str = cycle_thu.isoformat()
    prev_thu_str = (cycle_thu - timedelta(days=7)).isoformat()
    now_ist_str = now_ist.isoformat(timespec="seconds")

    excused_entry = ((war_state or {}).get("excused_players") or {}).get(tag)
    excused_same_sec = bool(excused_entry and excused_entry.get("section_index") == curr_sec)
    excused_days_set = set(excused_entry.get("days") or []) if excused_same_sec else set()
    # True only if the player was graded by our clan's EOW (or seeded from our clan's war log on first_run)
    has_clan_war_history = (info.get("last_war_actual_score") is not None) or bool(info.get("last_war_daily_decks"))

    if not is_active_battle:
        exit_status = info.get("status", "Pending")
        score = info.get("last_war_score")
        actual_score = info.get("last_war_actual_score")
        war_days = info.get("last_war_days", 4)
        saved_elig = list(info.get("last_war_eligible_days") or list(range(1, war_days + 1)))
        saved_daily = dict(info.get("last_war_daily_decks") or {})
        saved_excused = list(info.get("last_war_excused_days") or [])
        appeal_week = cycle_thu_str if early_done else prev_thu_str
        phase_label = "Day 4 (After Day 3 Early Finish)" if early_done else "Training Day"
        appeal_required = has_clan_war_history and exit_status in ("Red", "Orange")
        override_status = exit_status if appeal_required else None
        score_str = f"{score} medals" if score is not None else "Unvetted"
        return {
            "tag": tag,
            "name": info.get("name", tag),
            "role": info.get("role", "member"),
            "left_at": now_ist_str,
            "exit_cycle_week": cycle_thu_str,
            "appeal_war_week": appeal_week,
            "appeal_war_week_label": fmt_war_week_label(appeal_week),
            "appeal_days": [1, 2, 3, 4],
            "appeal_days_label": "Full War (All Battle Days)",
            "phase_type": "day4_early_finish" if early_done else "training",
            "phase_label": phase_label,
            "exit_timing": "post_war",
            "has_clan_war_history": has_clan_war_history,
            "war_days": war_days,
            "eval_days": war_days,
            "avail_days": len(saved_elig) if saved_elig else war_days,
            "eligible_days": saved_elig,
            "daily_decks": saved_daily,
            "excused_days": saved_excused,
            "actual_score": actual_score if actual_score is not None else score,
            "projected_score": score,
            "was_projected": False,
            "override_score": score if score is not None else 0,
            "status_at_exit": exit_status,
            "day_breakdown": "",
            "skipped_last_day": False,
            "was_excused": False,
            "appeal_required": appeal_required,
            "override_status": override_status,
            "appeal_approved": False,
            "summary": f"{phase_label} — Status: {exit_status} ({score_str})",
            "instant_detected": instant_detected,
        }

    # Active Battle Day exit
    day_start = parse_cr_time((war_state or {}).get("day_start_ist"))
    war_week_start = parse_cr_time((war_state or {}).get("war_week_start_ist"))
    hours_into_day = ((now_ist - day_start).total_seconds() / 3600.0) if day_start else 24.0
    decks_today = info.get("decks_today", 0)
    daily_decks = dict(info.get("daily_decks") or {})

    # Early Battle Day 1 exit (0-18h, 0/4 decks): evaluate against pre-war status (not Day 1 skip)
    if curr_day == 1 and decks_today == 0 and hours_into_day < PREV_DAY_KICK_WINDOW_HOURS:
        exit_status = info.get("status", "Pending")
        score = info.get("last_war_score")
        actual_score = info.get("last_war_actual_score")
        war_days = info.get("last_war_days", 4)
        saved_elig = list(info.get("last_war_eligible_days") or list(range(1, war_days + 1)))
        saved_daily = dict(info.get("last_war_daily_decks") or {})
        saved_excused = list(info.get("last_war_excused_days") or [])
        hrs_int = int(hours_into_day)
        mins_int = int((hours_into_day - hrs_int) * 60)
        phase_label = f"Battle Day 1 ({hrs_int}h {mins_int}m after reset — Pre-War / Last War window)"
        appeal_required = has_clan_war_history and exit_status in ("Red", "Orange")
        override_status = exit_status if appeal_required else None
        score_str = f"{score} medals" if score is not None else "Unvetted"
        return {
            "tag": tag,
            "name": info.get("name", tag),
            "role": info.get("role", "member"),
            "left_at": now_ist_str,
            "exit_cycle_week": cycle_thu_str,
            "appeal_war_week": prev_thu_str,
            "appeal_war_week_label": fmt_war_week_label(prev_thu_str),
            "appeal_days": [1, 2, 3, 4],
            "appeal_days_label": "Full War (All Battle Days)",
            "phase_type": "battle_day1_early",
            "phase_label": phase_label,
            "exit_timing": "pre_war_window",
            "has_clan_war_history": has_clan_war_history,
            "war_days": war_days,
            "eval_days": war_days,
            "avail_days": len(saved_elig) if saved_elig else war_days,
            "eligible_days": saved_elig,
            "daily_decks": saved_daily,
            "excused_days": saved_excused,
            "actual_score": actual_score if actual_score is not None else score,
            "projected_score": score,
            "was_projected": False,
            "override_score": score if score is not None else 0,
            "status_at_exit": exit_status,
            "day_breakdown": f"Day 1: {decks_today}/4",
            "skipped_last_day": False,
            "was_excused": False,
            "appeal_required": appeal_required,
            "override_status": override_status,
            "appeal_approved": False,
            "summary": f"{phase_label} — Pre-War Status: {exit_status} ({score_str})",
            "instant_detected": instant_detected,
        }

    if curr_day > 1 and decks_today == 0 and hours_into_day < PREV_DAY_KICK_WINDOW_HOURS:
        eval_days = curr_day - 1
        exit_timing = "after_prev_day"
        hrs_int = int(hours_into_day)
        mins_int = int((hours_into_day - hrs_int) * 60)
        phase_label = (
            f"Battle Day {curr_day} ({hrs_int}h {mins_int}m after Day {eval_days} reset — Day {eval_days} EOD window)"
        )
        last_completed_day = eval_days
        last_completed_decks = daily_decks.get(str(last_completed_day))
    else:
        eval_days = curr_day
        exit_timing = "mid_current_day"
        phase_label = f"Battle Day {curr_day} (current day)"
        last_completed_day = curr_day
        last_completed_decks = decks_today

    joined_dt = parse_cr_time(info.get("joined_at"))
    eligible_days = set()
    if joined_dt is None or war_week_start is None:
        eligible_days = set(range(1, eval_days + 1))
    else:
        for d in range(1, eval_days + 1):
            cutoff = war_week_start + timedelta(days=d) - timedelta(minutes=BUFFER_MINUTES)
            if joined_dt <= cutoff:
                eligible_days.add(d)
    avail_days = len(eligible_days)

    actual_medals = info.get("fame", 0)
    # Fresh Red joiner kicked on the same Battle Day they joined with 0 attacks/fame (vetting kick, no war slot used)
    is_vetting_kick_same_day = bool(
        not has_clan_war_history
        and info.get("status") == "Red"
        and info.get("decks_used", 0) == 0
        and decks_today == 0
        and actual_medals == 0
        and exit_timing == "mid_current_day"
        and joined_dt is not None
        and day_start is not None
        and joined_dt >= day_start
    )

    if avail_days == 0 or is_vetting_kick_same_day:
        base_status = info.get("status", "Pending")
        base_score = info.get("last_war_score")
        projected_score = base_score
        was_projected = False
        score_status = base_status
        skipped_last_day = False
        override_score = base_score if base_score is not None else 0
    else:
        if avail_days < eval_days:
            projected_score = round(actual_medals * (eval_days / avail_days))
            was_projected = True
        else:
            projected_score = actual_medals
            was_projected = False

        day_kick_thresh = round(KICK_THRESHOLD * eval_days / 4)
        day_safe_thresh = round(SAFE_THRESHOLD * eval_days / 4)
        score_status = classify_score(projected_score, day_kick_thresh, day_safe_thresh)[0]
        override_score = projected_score

        if last_completed_day in excused_days_set:
            skipped_last_day = False
        elif last_completed_decks is not None:
            skipped_last_day = last_completed_decks < 4
        else:
            skipped_last_day = info.get("decks_used", 0) < (avail_days * 4)

    # Build day-by-day deck breakdown string (only flag days the player was actually eligible for)
    breakdown_parts = []
    skipped_days = []
    for d in range(1, curr_day + 1):
        if d < curr_day:
            dk = daily_decks.get(str(d))
            if dk is not None:
                breakdown_parts.append(f"Day {d}: {dk}/4")
                if d in eligible_days and dk < 4 and d not in excused_days_set:
                    skipped_days.append(d)
        else:
            breakdown_parts.append(f"Day {d}: {decks_today}/4")
            if (
                not is_vetting_kick_same_day
                and exit_timing == "mid_current_day"
                and d in eligible_days
                and decks_today < 4
                and d not in excused_days_set
            ):
                skipped_days.append(d)
    day_breakdown = " | ".join(breakdown_parts)

    was_excused_for_exit = bool(
        excused_same_sec
        and last_completed_day in excused_days_set
        and not skipped_days
    )

    if not skipped_days:
        skipped_days = [last_completed_day] if last_completed_day >= 1 else [1, 2, 3, 4]
    appeal_days_label = (
        "Full War (All Battle Days)"
        if skipped_days == [1, 2, 3, 4]
        else ", ".join(f"Battle Day {d}" for d in skipped_days)
    )

    if was_excused_for_exit or is_vetting_kick_same_day:
        appeal_required = False
        override_status = None
    elif avail_days == 0:
        appeal_required = has_clan_war_history and score_status in ("Red", "Orange")
        override_status = score_status if appeal_required else None
    else:
        appeal_required = (score_status != "Green") or skipped_last_day
        if score_status == "Red" or skipped_last_day:
            override_status = "Red"
        elif score_status == "Orange":
            override_status = "Orange"
        else:
            override_status = None

    if is_vetting_kick_same_day:
        score_desc = f"Vetting kick (no war played) — Status: {score_status}"
    elif avail_days == 0:
        score_desc = f"Joined late — Pre-war Status: {score_status}"
    elif was_projected:
        score_desc = f"{actual_medals}→{projected_score} medals [{avail_days}/{eval_days}d] ({score_status})"
    else:
        score_desc = f"{actual_medals} medals ({score_status} at Day {eval_days})"

    skip_tag = f" | Skipped Day {last_completed_day}" if skipped_last_day else ""
    summary = f"{phase_label} | {day_breakdown} | {score_desc}{skip_tag}"

    snapshot_daily_decks = {}
    for d in range(1, eval_days + 1):
        if d < curr_day:
            dk = daily_decks.get(str(d))
            snapshot_daily_decks[str(d)] = int(dk) if dk is not None else 0
        else:
            snapshot_daily_decks[str(d)] = int(decks_today)

    return {
        "tag": tag,
        "name": info.get("name", tag),
        "role": info.get("role", "member"),
        "left_at": now_ist_str,
        "exit_cycle_week": cycle_thu_str,
        "appeal_war_week": cycle_thu_str,
        "appeal_war_week_label": fmt_war_week_label(cycle_thu_str),
        "appeal_days": skipped_days,
        "appeal_days_label": appeal_days_label,
        "phase_type": "battle_day",
        "phase_label": phase_label,
        "exit_timing": exit_timing,
        "has_clan_war_history": has_clan_war_history,
        "war_days": eval_days,
        "eval_days": eval_days,
        "avail_days": avail_days,
        "eligible_days": sorted(eligible_days),
        "daily_decks": snapshot_daily_decks,
        "excused_days": sorted(excused_days_set),
        "pre_war_score": info.get("last_war_score"),
        "pre_war_status": info.get("status"),
        "actual_score": actual_medals,
        "projected_score": projected_score,
        "was_projected": was_projected,
        "override_score": override_score,
        "status_at_exit": score_status,
        "day_breakdown": day_breakdown,
        "skipped_last_day": skipped_last_day,
        "was_excused": was_excused_for_exit,
        "appeal_required": appeal_required,
        "override_status": override_status,
        "appeal_approved": False,
        "summary": summary,
        "instant_detected": instant_detected,
    }


def apply_manual_score_to_exit_record(exit_rec, score, status):
    """Backfill a manually entered /score into an exit_history record for a Pending leaver."""
    if not exit_rec:
        return
    has_clan_war_history = exit_rec.get("has_clan_war_history", True)
    phase_type = exit_rec.get("phase_type")
    if phase_type in ("training", "day4_early_finish", "battle_day1_early") or exit_rec.get("avail_days", 0) == 0:
        exit_rec["status_at_exit"] = status
        exit_rec["actual_score"] = score
        exit_rec["projected_score"] = score
        exit_rec["was_projected"] = False
        exit_rec["override_score"] = score
        if not exit_rec.get("was_excused") and has_clan_war_history:
            exit_rec["appeal_required"] = status in ("Red", "Orange")
            exit_rec["override_status"] = status if status in ("Red", "Orange") else None
        phase_label = exit_rec.get("phase_label", "Post-War")
        exit_rec["summary"] = f"{phase_label} — Status: {status} ({score} medals, via /score)"
        return

    if not exit_rec.get("was_excused"):
        if has_clan_war_history:
            if status == "Red":
                exit_rec["appeal_required"] = True
                exit_rec["override_status"] = "Red"
                exit_rec["override_score"] = min(exit_rec.get("override_score", score), score)
            elif status == "Orange":
                exit_rec["appeal_required"] = True
                if exit_rec.get("override_status") != "Red":
                    exit_rec["override_status"] = "Orange"
                    exit_rec["override_score"] = min(exit_rec.get("override_score", score), score)
        if exit_rec.get("status_at_exit") == "Pending":
            exit_rec["status_at_exit"] = status


def send_pending_exit_alert(tag, archived, exit_rec, socials):
    """Send a quiet Discord notice when a Pending player leaves or is kicked before /score."""
    name = archived.get("name", tag)
    role = format_role(archived.get("role", "member"))
    badge = get_social_badge(tag, socials)[0]
    lines = [f"**Player:** {name} ({role}) {badge} (`{tag}`)"]

    p_score = archived.get("partial_score")
    p_decks = archived.get("partial_decks", 0)
    if p_score is not None:
        lines.append(f"**Captured Last War (Partial):** **{p_score} medals** ({p_decks} decks incl. training)")

    if exit_rec.get("day_breakdown"):
        lines.append(
            f"**War Progress:** {exit_rec['day_breakdown']} | **{archived.get('fame', 0)} medals**"
        )

    if archived.get("needs_vetting"):
        lines.append("**Status:** Left before auto-vetting completed — no action needed.")
    else:
        lines.append(
            f"**Status:** `/score` is no longer needed *(optional: run `/score tag:{tag} medals:<score>` "
            f"to cache their RoyaleAPI score in exit history if they try to rejoin)*."
        )

    if exit_rec.get("appeal_required"):
        lines.append(
            f"**Rejoin Rule:** 🚨 Appeal required in **{APPEALS_CHANNEL_NAME}** "
            f"({exit_rec.get('appeal_war_week_label')} — {exit_rec.get('appeal_days_label')})."
        )
    else:
        lines.append("**Rejoin Rule:** Archived in 7-day history *(will prompt for review again if they rejoin)*.")

    send_discord_embed(
        title=f"🚪 Pending Player Left / Kicked: {name}",
        description="\n".join(lines),
        color=0x95A5A6,
        ping=False,
    )


def send_member_left_alert(tag, archived, exit_rec, socials):
    """Send a quiet Discord notice when a non-suggested member leaves or is removed."""
    name = archived.get("name", tag)
    role = format_role(archived.get("role", "member"))
    badge = get_social_badge(tag, socials)[0]
    roster_status = archived.get("status", "Unknown")
    status_emoji = {"Green": "🟢", "Orange": "🟠", "Red": "🔴", "Pending": "⚪"}.get(roster_status, "⚪")
    roster_score = archived.get("last_war_score")
    score_str = f"{roster_score} medals" if roster_score is not None else "Unscored"

    lines = [
        f"**Player:** {name} ({role}) {badge} (`{tag}`)",
        f"**Roster Status:** {status_emoji} {roster_status} (**{score_str}**)",
        f"**Phase:** {exit_rec.get('phase_label', 'Unknown')}",
    ]

    if exit_rec.get("day_breakdown"):
        lines.append(
            f"**War Progress:** {exit_rec['day_breakdown']} | **{archived.get('fame', 0)} medals**"
        )

    if exit_rec.get("appeal_required"):
        lines.append(
            f"**Rejoin Rule:** 🚨 Appeal required in **{APPEALS_CHANNEL_NAME}** "
            f"({exit_rec.get('appeal_war_week_label')} — {exit_rec.get('appeal_days_label')})"
        )
        color = 0xE67E22
    else:
        lines.append("**Rejoin Rule:** ✅ No appeal required (may rejoin cleanly)")
        color = 0x3498DB

    send_discord_embed(
        title=f"👋 Member Left Clan: {name}",
        description="\n".join(lines),
        color=color,
        ping=False,
    )


def prune_exit_history(exit_history, war_state, now_ist):
    """Keep exit_history entries from the ongoing war cycle + previous war cycle (max 14 days)."""
    curr_thu = get_current_cycle_thursday(war_state, now_ist)
    min_thu = curr_thu - timedelta(days=7)
    for tag in list(exit_history.keys()):
        rec = exit_history[tag]
        left_dt = parse_cr_time(rec.get("left_at"))
        cycle_d = parse_ymd(rec.get("exit_cycle_week"))
        if not left_dt or (now_ist - left_dt) > timedelta(days=EXIT_HISTORY_MAX_DAYS):
            del exit_history[tag]
        elif cycle_d and cycle_d < min_thu:
            del exit_history[tag]


def get_join_requests_eligible_label(exit_rec, dep_rec, now_ist):
    """Return human-readable date when a blocked former member becomes eligible to use #join-requests."""
    candidates = []
    rec = exit_rec or {}
    cycle_d = parse_ymd(rec.get("exit_cycle_week"))
    if cycle_d:
        # Pruned when Training Day starts 2 cycles later (Monday = cycle_d + 11 days, after war ends)
        mon_date = cycle_d + timedelta(days=11)
        prefix = "Today, " if mon_date == now_ist.date() else ""
        candidates.append((
            mon_date,
            f"{prefix}{mon_date.strftime('%a, %b %d, %Y')} *(after war ends / Training Day starts)*",
        ))

    left_dt = parse_cr_time(rec.get("left_at"))
    if left_dt:
        exp_dt = left_dt + timedelta(days=EXIT_HISTORY_MAX_DAYS)
        candidates.append((
            exp_dt.date(),
            f"{exp_dt.strftime('%a, %b %d, %Y')} *(after {fmt_ist(exp_dt)})*",
        ))

    if candidates:
        candidates.sort(key=lambda x: x[0])
        return candidates[0][1]

    dep_left_dt = parse_cr_time((dep_rec or {}).get("left_at"))
    if dep_left_dt:
        exp_dt = dep_left_dt + timedelta(days=7)
        return f"{exp_dt.strftime('%a, %b %d, %Y')} *(after {fmt_ist(exp_dt)} or next End-of-War)*"
    return "Next Training Day *(after current exit history expires)*"


def calculate_appeal_projection(
    actual_score,
    war_days,
    eligible_days,
    daily_decks,
    existing_excused_days,
    appeal_days,
    fallback_score=None,
    is_mid_war_exit=False,
):
    """Compute deck-adjusted score and status for active or kicked-member appeals."""
    existing_set = {int(d) for d in (existing_excused_days or []) if 1 <= int(d) <= 4}
    appeal_set = {int(d) for d in (appeal_days or []) if 1 <= int(d) <= 4}
    merged_excused = sorted(existing_set | appeal_set)
    merged_label = (
        "All Battle Days (1–4)"
        if merged_excused == [1, 2, 3, 4]
        else ", ".join(f"Day {d}" for d in merged_excused)
    )

    eff_war_days = max(1, min(4, int(war_days or 4)))
    elig_set = {int(d) for d in (eligible_days or []) if 1 <= int(d) <= eff_war_days}
    applied_ex = sorted(set(merged_excused) & elig_set)
    saved_daily = dict(daily_decks or {})

    if actual_score is not None and saved_daily and elig_set:
        responsible_decks = 0
        for d in elig_set:
            if d in applied_ex:
                responsible_decks += min(4, max(0, int(saved_daily.get(str(d), 0))))
            else:
                responsible_decks += 4

        if responsible_decks > 0:
            if is_mid_war_exit:
                total_possible_decks = 16
                graded_score = round(actual_score * (16 / responsible_decks))
                normalized_4d = graded_score
                kick_thresh = KICK_THRESHOLD
                safe_thresh = SAFE_THRESHOLD
            else:
                total_possible_decks = eff_war_days * 4
                graded_score = round(actual_score * (total_possible_decks / responsible_decks))
                normalized_4d = round(actual_score * (16 / responsible_decks))
                kick_thresh = round(KICK_THRESHOLD * eff_war_days / 4)
                safe_thresh = round(SAFE_THRESHOLD * eff_war_days / 4)

            status = classify_score(graded_score, kick_thresh, safe_thresh)[0]
            return {
                "mode": "projected",
                "status": status,
                "score": normalized_4d,
                "graded_score": graded_score,
                "actual_score": actual_score,
                "responsible_decks": responsible_decks,
                "total_possible_decks": total_possible_decks,
                "war_days": eff_war_days,
                "kick_thresh": kick_thresh,
                "safe_thresh": safe_thresh,
                "merged_excused": merged_excused,
                "merged_label": merged_label,
                "is_mid_war_exit": is_mid_war_exit,
            }

        # Responsible decks == 0 (Choice B): 1-week Safe pass (Green 1800) until next EOW grades live
        return {
            "mode": "zero_decks_safe",
            "status": "Green",
            "score": SAFE_THRESHOLD,
            "graded_score": SAFE_THRESHOLD,
            "actual_score": actual_score,
            "responsible_decks": 0,
            "total_possible_decks": 16 if is_mid_war_exit else (eff_war_days * 4),
            "war_days": eff_war_days,
            "kick_thresh": KICK_THRESHOLD,
            "safe_thresh": SAFE_THRESHOLD,
            "merged_excused": merged_excused,
            "merged_label": merged_label,
            "is_mid_war_exit": is_mid_war_exit,
        }

    # No per-day deck history (legacy / /score / first_run / late joiner with 0 eligible days)
    if fallback_score is not None and fallback_score >= KICK_THRESHOLD:
        fb_status = classify_score(fallback_score)[0]
        return {
            "mode": "fallback_prior",
            "status": fb_status,
            "score": fallback_score,
            "graded_score": fallback_score,
            "actual_score": actual_score,
            "responsible_decks": None,
            "total_possible_decks": 16,
            "war_days": eff_war_days,
            "kick_thresh": KICK_THRESHOLD,
            "safe_thresh": SAFE_THRESHOLD,
            "merged_excused": merged_excused,
            "merged_label": merged_label,
            "is_mid_war_exit": is_mid_war_exit,
        }
    return {
        "mode": "zero_decks_safe",
        "status": "Green",
        "score": SAFE_THRESHOLD,
        "graded_score": SAFE_THRESHOLD,
        "actual_score": actual_score,
        "responsible_decks": None,
        "total_possible_decks": 16,
        "war_days": eff_war_days,
        "kick_thresh": KICK_THRESHOLD,
        "safe_thresh": SAFE_THRESHOLD,
        "merged_excused": merged_excused,
        "merged_label": merged_label,
        "is_mid_war_exit": is_mid_war_exit,
    }


def format_exit_history_banner(rec, mode="vet"):
    """Format a clear Discord warning or info block for a former member exit record."""
    left_dt = parse_cr_time(rec.get("left_at"))
    left_str = fmt_ist_date(left_dt) if left_dt else "Recently"
    if rec.get("instant_detected"):
        left_str = "Just now (left/kicked since last poll)"

    status_emoji = {"Red": "🔴", "Orange": "🟠", "Green": "🟢"}.get(rec.get("status_at_exit"), "⚪")
    if rec.get("was_projected") and rec.get("projected_score") is not None:
        score_line = f"{rec.get('actual_score', 0)}→**{rec['projected_score']} medals** [{rec.get('avail_days')}/{rec.get('eval_days')}d]"
    elif rec.get("projected_score") is not None:
        score_line = f"**{rec['projected_score']} medals**"
    else:
        score_line = "Unvetted"

    decks_line = f"\n• **Battle Day Decks:** {rec['day_breakdown']}" if rec.get("day_breakdown") else ""

    if rec.get("appeal_required") and not rec.get("appeal_approved"):
        if mode == "direct_rejoin":
            header = "🚨 **FORMER MEMBER REJOINED (NO APPEAL):**"
            action = f"👉 Kick or ask them to submit an appeal in **{APPEALS_CHANNEL_NAME}** (Week: `{rec.get('appeal_war_week_label')}`, Days: `{rec.get('appeal_days_label')}`)."
        elif mode == "committed":
            header = "⚠️ **FORMER MEMBER — APPEAL REQUIRED:**"
            action = f"👉 **Reject here** and ask them to appeal in **{APPEALS_CHANNEL_NAME}** (Week: `{rec.get('appeal_war_week_label')}`, Days: `{rec.get('appeal_days_label')}`)."
        else:
            header = "🚨 **FORMER MEMBER — APPEAL REQUIRED:**"
            action = f"👉 **Do not accept yet** — ask them to appeal in **{APPEALS_CHANNEL_NAME}** (Week: `{rec.get('appeal_war_week_label')}`, Days: `{rec.get('appeal_days_label')}`)."

        skip_note = " *(Skipped Battle Day decks)*" if rec.get("skipped_last_day") else ""
        return (
            f"{header}\n"
            f"• **Left / Kicked:** {left_str} — {rec.get('phase_label', 'Unknown')}\n"
            f"• **Score & Status at Exit:** {status_emoji} {rec.get('status_at_exit', 'Unknown')} — {score_line}{skip_note}"
            f"{decks_line}\n"
            f"{action}"
        )

    approved_note = " *(Appeal approved)*" if rec.get("appeal_approved") else ""
    excused_note = " *(Excused)*" if rec.get("was_excused") else ""
    no_war_note = " *(No clan war played)*" if (rec.get("has_clan_war_history") is False and not rec.get("appeal_required")) else ""
    return (
        f"ℹ️ **Previous Clan Member{approved_note}{excused_note}{no_war_note}:** Left {left_str} "
        f"({rec.get('phase_label', 'Unknown')} — {status_emoji} {rec.get('status_at_exit', 'Green')}, {score_line})"
        + (f" | {rec['day_breakdown']}" if rec.get("day_breakdown") else "")
    )


# ==========================================
# OPPONENT SPY CACHE & TODAY'S DECK CHECK
# ==========================================
def refresh_opponent_spy_cache(race_resp, war_state):
    """Cache 10-week opponent riverracelog players once per week + live current-week participants."""
    clans = race_resp.get("clans", [])
    opponents = {
        c["tag"]: c.get("name", c["tag"])
        for c in clans
        if c.get("tag") and c["tag"] != CLAN_TAG
    }
    if not opponents:
        return

    section_idx = race_resp.get("sectionIndex")
    week_key = f"{section_idx}|{'|'.join(sorted(opponents.keys()))}"
    cache = war_state.get("opponent_spy_cache") or {}

    if cache.get("week_key") != week_key or cache.get("incomplete"):
        hist_players = {}
        incomplete = False
        for opp_tag, opp_name in opponents.items():
            rlog = api_get(f"/clans/{encode_tag(opp_tag)}/riverracelog?limit=10")
            if rlog is None:
                incomplete = True
                continue
            for weeks_ago, item in enumerate(rlog.get("items", []), start=1):
                for standing in item.get("standings", []):
                    if standing.get("clan", {}).get("tag") != opp_tag:
                        continue
                    for p in standing["clan"].get("participants", []):
                        if p.get("decksUsed", 0) > 0 or p.get("fame", 0) > 0:
                            p_tag = p["tag"]
                            existing = hist_players.get(p_tag)
                            if not existing or weeks_ago < existing["weeks_ago"]:
                                hist_players[p_tag] = {
                                    "clan_tag": opp_tag,
                                    "clan_name": opp_name,
                                    "weeks_ago": weeks_ago,
                                }
                    break

        cache = {
            "week_key": week_key,
            "incomplete": incomplete,
            "opponents": opponents,
            "players": hist_players,
            "current_week_players": {},
        }

    curr_week_players = {}
    for c in clans:
        opp_tag = c.get("tag")
        if not opp_tag or opp_tag == CLAN_TAG:
            continue
        opp_name = c.get("name", opp_tag)
        for p in c.get("participants", []):
            if p.get("decksUsed", 0) > 0 or p.get("fame", 0) > 0:
                curr_week_players[p["tag"]] = {
                    "clan_tag": opp_tag,
                    "clan_name": opp_name,
                }

    cache["opponents"] = opponents
    cache["current_week_players"] = curr_week_players
    war_state["opponent_spy_cache"] = cache


def check_today_war_decks_elsewhere(battles, war_state, player_tag=None):
    """Return count of war decks used in another clan since today's Battle Day reset."""
    if not war_state or war_state.get("period_type") not in WAR_PERIOD_TYPES:
        return 0
    if is_early_war_finished(war_state):
        return 0
    day_start = parse_cr_time(war_state.get("day_start_ist"))
    if not day_start:
        return 0

    decks_used = 0
    for b in battles:
        if not isinstance(b, dict) or b.get("type") not in WAR_BATTLE_TYPES:
            continue
        bt = parse_cr_time(b.get("battleTime"))
        if not bt or bt < day_start:
            continue
        team_info = get_player_team_entry(b, player_tag)
        if not team_info:
            continue
        clan_tag = (team_info.get("clan") or {}).get("tag")
        if clan_tag == CLAN_TAG:
            continue
        cards = team_info.get("cards") or []
        decks_used += max(1, len(cards) // 8)
    return min(4, decks_used)


def check_opponent_spy(tag, battles, war_state):
    """Check if player matches any active opponent via battlelog, current week, or 10-week cache (deduplicated per clan)."""
    cache = (war_state or {}).get("opponent_spy_cache") or {}
    opponents = cache.get("opponents") or {}
    if not opponents:
        return []

    matches = {}

    def add_match(c_tag, c_name, reason):
        entry = matches.setdefault(c_tag, {"name": c_name, "reasons": []})
        if reason not in entry["reasons"]:
            entry["reasons"].append(reason)

    for b in battles:
        team_info = get_player_team_entry(b, tag)
        if not team_info:
            continue
        c_tag = (team_info.get("clan") or {}).get("tag")
        if c_tag in opponents:
            add_match(c_tag, opponents[c_tag], "recent battlelog")

    curr_match = (cache.get("current_week_players") or {}).get(tag)
    if curr_match:
        add_match(curr_match["clan_tag"], curr_match["clan_name"], "current war week")

    hist_match = (cache.get("players") or {}).get(tag)
    if hist_match:
        wk = hist_match["weeks_ago"]
        wk_label = "1 week ago" if wk == 1 else f"{wk} weeks ago"
        add_match(hist_match["clan_tag"], hist_match["clan_name"], wk_label)

    alerts = []
    for c_tag, info in matches.items():
        reason_str = " & ".join(info["reasons"])
        alerts.append(
            f"🚨 **SPY ALERT:** Matched opponent **{info['name']}** (`{c_tag}`) — **{reason_str}**!"
        )
    return alerts


def run_joiner_safety_check(tag, war_state):
    """Run Opponent Spy Check + Today's War Deck Check via /battlelog for a joining/appealing player."""
    raw_battles = api_get(f"/players/{encode_tag(tag)}/battlelog")
    if raw_battles is None:
        return {
            "api_failed": True,
            "decks_elsewhere": 0,
            "spy_alerts": [],
            "skipped_battles": 0,
            "warning_lines": [],
        }

    battles, skipped_battles = filter_valid_battles(raw_battles, tag)
    decks_elsewhere = check_today_war_decks_elsewhere(battles, war_state, player_tag=tag)
    spy_alerts = check_opponent_spy(tag, battles, war_state)

    warning_lines = []
    if decks_elsewhere > 0:
        warning_lines.append(
            f"⚠️ **War Deck Alert:** Already used **{decks_elsewhere}/4** war deck(s) in another clan today!"
        )
    warning_lines.extend(spy_alerts)

    return {
        "api_failed": False,
        "decks_elsewhere": decks_elsewhere,
        "spy_alerts": spy_alerts,
        "skipped_battles": skipped_battles,
        "warning_lines": warning_lines,
    }


# ==========================================
# 50/50 HOLD-LIST KICK SUGGESTION
# ==========================================
def build_kick_candidates(roster, socials, target_status):
    candidates = []
    for tag, info in roster.items():
        if info.get("status") != target_status:
            continue

        joined_dt = parse_cr_time(info.get("joined_at"))
        bonus, social_tier = get_social_priority(tag, socials)
        last_score = info.get("last_war_score") or 0
        eff_score = last_score + bonus
        joined_ts = joined_dt.timestamp() if joined_dt else 0

        candidates.append({
            "tag": tag,
            "name": info["name"],
            "role": format_role(info.get("role", "member")),
            "score": last_score,
            "bonus": bonus,
            "eff_score": eff_score,
            "social_tier": social_tier,
            "joined_ts": joined_ts,
            "badge": get_social_badge(tag, socials)[0],
        })

    candidates.sort(key=lambda x: (
        x["eff_score"],
        x["social_tier"],
        -x["joined_ts"],
    ))
    return candidates


def fmt_kick_score(m):
    if m["bonus"] > 0:
        return f"**{m['score']}** (+{m['bonus']}=**{m['eff_score']}**) medals"
    return f"**{m['score']} medals**"


def fmt_mini_line(idx, m):
    label_part = f" — {m['label']}" if m.get("label") else ""
    return f"{idx}. **{m['name']}** ({m['role']}) (`{m['tag']}`){label_part}"


def post_hold_kick_suggestion(
    roster,
    war_state,
    socials,
    trigger_name,
    trigger_action="joined",
    live_member_count=None,
    active_minis=None,
):
    effective_count = live_member_count if live_member_count is not None else len(roster)
    if effective_count < 50:
        return

    mini_list = list(active_minis or [])
    is_battle_day = war_state.get("period_type") in WAR_PERIOD_TYPES and not is_early_war_finished(war_state)
    curr_period_idx = war_state.get("period_index")
    war_day_num = max(1, min(4, (curr_period_idx % 7) - 2)) if (is_battle_day and curr_period_idx is not None) else 0

    pending_members = [
        {
            "tag": tag,
            "name": info["name"],
            "role": format_role(info.get("role", "member")),
            "badge": get_social_badge(tag, socials)[0],
            "url": f"https://royaleapi.com/player/{tag.replace('#', '')}",
            "needs_vetting": bool(info.get("needs_vetting")),
            "partial_score": info.get("partial_score"),
            "partial_decks": info.get("partial_decks", 0),
        }
        for tag, info in roster.items()
        if info.get("status") == "Pending"
    ]
    if pending_members:
        pending_lines = []
        for m in pending_members:
            if m["needs_vetting"]:
                action_note = "⏳ *Auto-vetting queued for next poll*"
            else:
                captured_note = (
                    f"Captured: **{m['partial_score']} medals** ({m['partial_decks']} decks incl. training) | "
                    if m["partial_score"] is not None
                    else ""
                )
                action_note = f"{captured_note}[RoyaleAPI]({m['url']}) — `/score tag:{m['tag']} medals:<score>`"
            pending_lines.append(
                f"• **{m['name']}** ({m['role']}) {m['badge']} (`{m['tag']}`) — {action_note}"
            )
        mini_block = ""
        if mini_list:
            mini_lines = [fmt_mini_line(i, m) for i, m in enumerate(mini_list, start=1)]
            mini_block = (
                f"\n\n**🤖 Active Mini Accounts in Clan (Remove to Free Slot):**\n"
                + "\n".join(mini_lines)
            )
        desc = (
            f"Clan is at **50/50** after **{trigger_name}** {trigger_action}.\n"
            f"Classify the unvetted **Pending** player(s) first — once none remain, the 50/50 kick list will post automatically if still needed.\n\n"
            f"**⚪ Pending Review ({len(pending_members)}):**\n"
            + "\n".join(pending_lines)
            + mini_block
        )
        send_discord_embed(
            title="⚪ 50/50 Reached — Pending Players Need /score First",
            description=desc,
            color=0x95A5A6,
        )
        return

    red_members = build_kick_candidates(roster, socials, "Red")

    if is_battle_day:
        if not mini_list and not red_members:
            war_state.pop("last_50_50_kicks", None)
            return
        sections = []
        if mini_list:
            mini_lines = [fmt_mini_line(i, m) for i, m in enumerate(mini_list, start=1)]
            sections.append("**🤖 Active Mini Accounts (Remove First):**\n" + "\n".join(mini_lines))
        if red_members:
            red_lines = [
                f"{i}. **{m['name']}** ({m['role']}) {m['badge']} — {fmt_kick_score(m)} (`{m['tag']}`)"
                for i, m in enumerate(red_members, start=1)
            ]
            sections.append("**🔴 Unkicked Red Members (Kick First):**\n" + "\n".join(red_lines))
        if mini_list:
            top_pick = mini_list[0]
            war_state.pop("last_50_50_kicks", None)
            title = (
                f"⚖️ 50/50 Battle Day {war_day_num} — Remove Mini / Unkicked Red"
                if red_members
                else f"⚖️ 50/50 Battle Day {war_day_num} — Remove Active Mini"
            )
            embed_color = 0xE74C3C if red_members else 0x9B59B6
        else:
            top_pick = red_members[0]
            war_state["last_50_50_kicks"] = [top_pick["tag"]]
            title = f"⚖️ 50/50 Battle Day {war_day_num} — Unkicked Red Review"
            embed_color = 0xE74C3C
        desc = (
            f"Clan is at **50/50** after **{trigger_name}** {trigger_action} (Battle Day {war_day_num} — Hold kicks skipped).\n"
            f"**Recommended Removal:** 👉 **{top_pick['name']}** (`{top_pick['tag']}`)\n\n"
            + "\n\n".join(sections)
        )
        send_discord_embed(
            title=title,
            description=desc,
            color=embed_color,
        )
        return

    hold_members = build_kick_candidates(roster, socials, "Orange")

    if not mini_list and not red_members and not hold_members:
        war_state.pop("last_50_50_kicks", None)
        desc = f"Triggered after **{trigger_name}** {trigger_action}. No active minis, Red, or eligible Orange (Hold) members to remove."
        send_discord_embed(
            title="✅ Clan at 50/50 — Hold List Empty",
            description=desc,
            color=0x2ECC71,
        )
        return

    sections = []
    if mini_list:
        mini_lines = [fmt_mini_line(i, m) for i, m in enumerate(mini_list, start=1)]
        sections.append("**🤖 Active Mini Accounts (Remove First):**\n" + "\n".join(mini_lines))

    if red_members:
        red_lines = [
            f"{i}. **{m['name']}** ({m['role']}) {m['badge']} — {fmt_kick_score(m)} (`{m['tag']}`)"
            for i, m in enumerate(red_members, start=1)
        ]
        sections.append("**🔴 Unkicked Red Members (Kick First):**\n" + "\n".join(red_lines))

    if hold_members:
        lines = [
            f"{i}. **{m['name']}** ({m['role']}) {m['badge']} — {fmt_kick_score(m)} (`{m['tag']}`)"
            for i, m in enumerate(hold_members, start=1)
        ]
        sections.append("**🟠 Hold List Priority:**\n" + "\n".join(lines))

    mode_label = "Active Minis First → Lowest Medals + Social Priority (+50 IG / +100 DC) → Newest"
    if mini_list:
        top_pick = mini_list[0]
        war_state.pop("last_50_50_kicks", None)
        embed_color = 0x9B59B6
    elif red_members:
        top_pick = red_members[0]
        war_state["last_50_50_kicks"] = [top_pick["tag"]]
        embed_color = 0xE74C3C
    else:
        top_pick = hold_members[0]
        war_state["last_50_50_kicks"] = [top_pick["tag"]]
        embed_color = 0xE67E22

    desc = (
        f"Clan is at **50/50** after **{trigger_name}** {trigger_action}.\n"
        f"**Sorting Rule:** {mode_label}\n"
        f"**Recommended Kick (to maintain 49/50):** 👉 **{top_pick['name']}** (`{top_pick['tag']}`)\n\n"
        + "\n\n".join(sections)
    )
    send_discord_embed(
        title="⚖️ 50/50 Roster Optimization — Suggested Kick",
        description=desc,
        color=embed_color,
    )


# ==========================================
# MODULE A: NEW JOINER VETTING
# ==========================================
def get_last_completed_war_window():
    log = api_get(f"/clans/{encode_tag(CLAN_TAG)}/riverracelog?limit=1")
    if not log or not log.get("items"):
        return None, None, None, None
    latest = log["items"][0]
    war_end = parse_cr_time(latest["createdDate"])
    if not war_end:
        return None, None, None, None
    war_start = war_end - timedelta(days=4)
    return war_start, war_end, latest["seasonId"], latest["sectionIndex"]


def vet_new_joiner(
    member,
    war_start,
    war_end,
    target_season,
    target_section,
    war_state=None,
    is_applicant=False,
    exit_record=None,
    extra_warnings=None,
):
    tag = member["tag"]
    name = member["name"]
    clean_tag = tag.replace("#", "")
    rapi_url = f"https://royaleapi.com/player/{clean_tag}"

    raw_battles = api_get(f"/players/{encode_tag(tag)}/battlelog")
    if raw_battles is None:
        return "Pending", None, True, None

    battles, skipped_battles = filter_valid_battles(raw_battles, tag)

    badge, in_social = get_social_badge(tag, load_json(SOCIALS_FILE, {}))
    social_note = get_social_vetting_note(in_social)

    warning_lines = []
    appeal_alert = False
    if exit_record:
        mode = "vet" if is_applicant else "direct_rejoin"
        warning_lines.append(format_exit_history_banner(exit_record, mode=mode))
        if exit_record.get("appeal_required") and not exit_record.get("appeal_approved"):
            appeal_alert = True
    if extra_warnings:
        warning_lines.extend(extra_warnings)

    decks_elsewhere = check_today_war_decks_elsewhere(battles, war_state, player_tag=tag)
    if decks_elsewhere > 0:
        warning_lines.append(
            f"⚠️ **War Deck Alert:** Already used **{decks_elsewhere}/4** war deck(s) in another clan today!"
        )
    spy_alerts = check_opponent_spy(tag, battles, war_state)
    warning_lines.extend(spy_alerts)
    if skipped_battles > 0:
        entry_word = "entry" if skipped_battles == 1 else "entries"
        warning_lines.append(
            f"ℹ️ **Battlelog Notice:** Skipped **{skipped_battles}** empty/malformed battle {entry_word} returned by Supercell."
        )
    warning_block = ("\n".join(warning_lines) + "\n\n") if warning_lines else ""

    title_prefix = ""
    if spy_alerts:
        title_prefix += "🚨 SPY | "
    if appeal_alert:
        title_prefix += "🚨 APPEAL REQ | "

    ovr_status = (exit_record or {}).get("override_status") if (appeal_alert and not is_applicant) else None
    ovr_verdict = (
        "🔴 OVERRIDDEN TO RED"
        if ovr_status == "Red"
        else ("🟠 OVERRIDDEN TO HOLD" if ovr_status == "Orange" else None)
    )

    war_window_clans = []
    clan_names = {}
    oldest_bt = None
    unclanned_window_battles = 0

    for b in battles:
        team_info = get_player_team_entry(b, tag)
        if not team_info:
            continue
        bt = parse_cr_time(b.get("battleTime"))
        if bt:
            if oldest_bt is None or bt < oldest_bt:
                oldest_bt = bt
            if war_start <= bt < war_end:
                clan_info = team_info.get("clan")
                if clan_info and clan_info.get("tag"):
                    c_tag = clan_info["tag"]
                    if c_tag not in war_window_clans:
                        war_window_clans.append(c_tag)
                    if clan_info.get("name"):
                        clan_names[c_tag] = clan_info["name"]
                else:
                    unclanned_window_battles += 1

    if not war_window_clans:
        if ovr_verdict:
            status_line = f"**Assigned Roster Status:** {ovr_verdict} *(auto-overridden by unappealed exit — no `/score` needed)*"
            check_line = f"👉 **[View RoyaleAPI CW2 History]({rapi_url})** *(for reference)*"
            title_txt = f"{title_prefix}New Joiner: {name} — {ovr_verdict}"
        else:
            action_suffix = (
                "before accepting."
                if is_applicant
                else f"& run `/score tag:{tag} medals:<score>`."
            )
            full_window_covered = oldest_bt is not None and oldest_bt <= war_start

            if unclanned_window_battles > 0 and full_window_covered:
                status_line = "**Status:** Not part of any clan during last war window."
                check_line = f"👉 **[Check RoyaleAPI CW2 History]({rapi_url})** for **latest moving avg** {action_suffix}"
            else:
                status_line = (
                    "**Status:** Partial battlelog (unclanned in recent battles; earlier war battles may be truncated)."
                    if unclanned_window_battles > 0
                    else "**Status:** No battles found in last war window."
                )
                check_line = (
                    f"👉 **[Check RoyaleAPI CW2 History]({rapi_url})** for **exact last week war medals** "
                    f"(or **latest moving avg** if not in a clan that week) {action_suffix}"
                )
            title_txt = f"{title_prefix}🔎 {'Applicant' if is_applicant else 'New Joiner'}: {name} (Check RoyaleAPI)"

        desc = (
            f"{warning_block}"
            f"**Player:** {name} {badge} (`{tag}`)\n"
            f"{status_line}\n"
            f"{check_line}"
            f"{social_note}"
        )
        send_discord_embed(
            title=title_txt,
            description=desc,
            color=0xE74C3C if (spy_alerts or appeal_alert) else 0x95A5A6,
            url=rapi_url,
        )
        return "Pending", None, False, None

    total_fame = 0
    total_decks = 0
    clan_notes = []
    deleted_clan_found = False

    for c_tag in war_window_clans:
        c_name = clan_names.get(c_tag, "")
        c_label = f"{c_name} (`{c_tag}`)" if c_name else f"`{c_tag}`"

        status_code, rlog = api_get(f"/clans/{encode_tag(c_tag)}/riverracelog?limit=3", return_status=True)
        if rlog is None:
            if status_code == 404:
                clan_notes.append(f"{c_label} (clan not found / deleted)")
                deleted_clan_found = True
                continue
            return "Pending", None, True, None

        matched_war = None
        for item in rlog.get("items", []):
            if item["seasonId"] == target_season and item["sectionIndex"] == target_section:
                matched_war = item
                break

        if not matched_war:
            clan_notes.append(f"{c_label} (did not participate in war)")
            continue

        found_in_standing = False
        for standing in matched_war.get("standings", []):
            if standing["clan"]["tag"] == c_tag:
                s_name = standing["clan"].get("name") or c_name
                s_label = f"{s_name} (`{c_tag}`)" if s_name else f"`{c_tag}`"
                for p in standing["clan"].get("participants", []):
                    if p["tag"] == tag:
                        total_fame += p.get("fame", 0)
                        total_decks += p.get("decksUsed", 0)
                        clan_notes.append(
                            f"{s_label}: {p.get('fame', 0)} medals ({p.get('decksUsed', 0)} decks incl. training)"
                        )
                        found_in_standing = True
                        break
                if not found_in_standing:
                    clan_notes.append(f"{s_label}: 0 medals (left mid-war or 0 attacks)")
                break
        else:
            clan_notes.append(f"{c_label}: 0 medals (left mid-war or 0 attacks)")

    status, verdict, color = classify_score(total_fame)
    is_truncated = oldest_bt is not None and oldest_bt > war_start
    is_partial_pending = status != "Green" and (is_truncated or deleted_clan_found)

    truncation_note = ""
    if is_partial_pending:
        status = "Pending"
        verdict = "⚪ PENDING"
        color = 0x95A5A6
        if not ovr_verdict:
            action_hint = "before deciding" if is_applicant else "to finalize"
            score_hint = "" if is_applicant else " & run `/score`"
            reason_parts = []
            if is_truncated:
                reason_parts.append(f"reaches back to {fmt_ist_date(oldest_bt)} — earlier clan(s) may be missing")
            if deleted_clan_found:
                reason_parts.append("a prior clan was deleted on Supercell (404)")
            truncation_note = (
                f"\n\n⚠️ **Partial History** ({'; '.join(reason_parts)}):\n"
                f"👉 **[Check RoyaleAPI CW2 History]({rapi_url})** {action_hint}:\n"
                f"• **Unlisted / deleted last-week clan shown?** Add its score to the **{total_fame}** captured above (≤16 battle decks){score_hint}.\n"
                f"• **RoyaleAPI is stale / missing last week (or shows no other clan)?** Trust the **{total_fame}** captured from Supercell{score_hint} "
                f"(only use **latest moving avg** if an earlier clan is clearly untracked)."
            )

    display_verdict = verdict
    override_note = ""
    if ovr_verdict and (ovr_status == "Red" or (ovr_status == "Orange" and status != "Red")):
        display_verdict = ovr_verdict
        override_note = f" *(Raw score verdict: {verdict})*"

    if spy_alerts or appeal_alert:
        color = 0xE74C3C

    desc = (
        f"{warning_block}"
        f"**Player:** {name} {badge} (`{tag}`) | **Verdict:** {display_verdict}{override_note}\n"
        f"**Last War Cumulative Score:** **{total_fame} medals** ({total_decks} decks incl. training)\n"
        f"**Clans Checked:**\n• " + "\n• ".join(clan_notes)
        + f"{truncation_note}"
        + f"{social_note}"
    )
    send_discord_embed(
        title=f"{title_prefix}{'Applicant' if is_applicant else 'New Joiner'} Vetting: {name} — {display_verdict}",
        description=desc,
        color=color,
        url=rapi_url if (is_partial_pending and not ovr_verdict) else None,
    )
    partial_info = {"score": total_fame, "decks": total_decks} if is_partial_pending else None
    return status, (None if is_partial_pending else total_fame), False, partial_info


# ==========================================
# MODULE B: DAILY EOD & END-OF-WAR REPORTS
# ==========================================
MID_WAR_SAFE_LEAD = 2500
COLOSSEUM_SAFE_LEAD = 4000
SLACKER_MIN_LOGINS = 5


def get_mid_war_kick_status(war_state):
    standings = war_state.get("daily_standings") or []
    period_type = war_state.get("period_type")
    if not standings:
        return None

    ranked = sorted(standings, key=lambda x: x.get("points", 0), reverse=True)
    our_rank = None
    our_points = 0
    for idx, c in enumerate(ranked, start=1):
        if c.get("tag") == CLAN_TAG:
            our_rank = idx
            our_points = c.get("points", 0)
            break

    if our_rank is None:
        return None

    is_colosseum = period_type == "colosseum"
    safe_lead = COLOSSEUM_SAFE_LEAD if is_colosseum else MID_WAR_SAFE_LEAD

    if our_rank == 1:
        second_points = ranked[1].get("points", 0) if len(ranked) > 1 else 0
        lead = our_points - second_points
        if lead >= safe_lead:
            return {
                "active": False,
                "kick_count": 0,
                "banner": f"🛡️ **Mid-War Kicks: PAUSED** — Rank **#1** (+{lead:,} lead ≥ {safe_lead:,} safe buffer)",
            }
        label = "Colosseum" if is_colosseum else "Battle Day"
        return {
            "active": True,
            "kick_count": 2,
            "banner": f"🚨 **Mid-War Kicks: ACTIVE** — Rank **#1** (+{lead:,} lead < {safe_lead:,} {label} buffer) → **Kick 2**",
        }

    first_points = ranked[0].get("points", 0)
    deficit = first_points - our_points
    return {
        "active": True,
        "kick_count": 3,
        "banner": f"🚨 **Mid-War Kicks: ACTIVE** — Rank **#{our_rank}** (-{deficit:,} behind 1st) → **Kick 3**",
    }


def post_daily_eod_report(
    war_day_num,
    roster,
    war_state,
    socials,
    is_live=False,
    skip_mid_war_kicks=False,
    active_tags=None,
):
    day_start = parse_cr_time(war_state.get("day_start_ist"))
    war_week_start = parse_cr_time(war_state.get("war_week_start_ist"))
    if not war_week_start and day_start:
        war_week_start = day_start - timedelta(days=war_day_num - 1)

    excused_map = war_state.get("excused_players") or {}
    curr_sec = war_state.get("section_index")

    logged_in_offenders = []
    inactive_offenders = []
    kick_pool = []
    suggested_kick_tags = []

    for tag, info in roster.items():
        if active_tags is not None and tag not in active_tags:
            continue

        decks = info.get("decks_today", 0)
        if decks >= 4:
            continue

        joined_dt = parse_cr_time(info.get("joined_at"))
        avail_days = war_day_num
        if war_week_start and joined_dt:
            avail_days = 0
            for d in range(1, war_day_num + 1):
                cutoff = war_week_start + timedelta(days=d) - timedelta(minutes=BUFFER_MINUTES)
                if joined_dt <= cutoff:
                    avail_days += 1
            if avail_days == 0:
                continue

        logins = info.get("login_count", 0)
        last_seen = parse_cr_time(info.get("last_seen"))
        logged_in_today = logins > 0 or decks > 0 or (last_seen and day_start and last_seen >= day_start)
        effective_logins = max(logins, 1) if logged_in_today else logins

        current_medals = info.get("fame", 0)
        elongated_medals = round(current_medals * (war_day_num / avail_days))
        if avail_days < war_day_num:
            now_str = f"{current_medals}→**{elongated_medals}** [{avail_days}/{war_day_num}d]"
        else:
            now_str = f"**{current_medals}**"

        raw_prev = info.get("last_war_score")
        prev_medals_sort = raw_prev if raw_prev is not None else 0
        prev_medals_str = str(raw_prev) if raw_prev is not None else "N/A"
        prev_eff = raw_prev if raw_prev is not None else round(elongated_medals * (4 / war_day_num))
        combined_score = prev_eff + elongated_medals

        excuse_info = excused_map.get(tag)
        is_excused_today = bool(
            excuse_info
            and excuse_info.get("section_index") == curr_sec
            and war_day_num in (excuse_info.get("days") or [])
        )

        entry = {
            "name": info["name"],
            "tag": tag,
            "role": info.get("role", "member"),
            "decks": decks,
            "skipped": 4 - decks,
            "logins": effective_logins,
            "elongated_medals": elongated_medals,
            "now_str": now_str,
            "prev_medals_sort": prev_medals_sort,
            "prev_medals_str": prev_medals_str,
            "combined_score": combined_score,
            "last_seen_str": fmt_ist(last_seen) if last_seen else "Unknown",
            "last_seen_date_str": fmt_ist_date(last_seen) if last_seen else "Unknown",
            "badge": get_social_badge(tag, socials)[0],
            "excused_today": is_excused_today,
        }

        if logged_in_today:
            logged_in_offenders.append(entry)
        else:
            inactive_offenders.append(entry)

        if entry["role"] != "leader" and not is_excused_today:
            kick_pool.append(entry)

    logged_in_offenders.sort(key=lambda x: (
        x["decks"],
        -x["logins"],
        x["elongated_medals"],
        x["prev_medals_sort"],
    ))
    inactive_offenders.sort(key=lambda x: (
        x["decks"],
        x["elongated_medals"],
        x["prev_medals_sort"],
    ))

    if not logged_in_offenders and not inactive_offenders:
        desc = "Everyone has completed all 4/4 war battles! 🎉"
    else:
        sections = []

        if not skip_mid_war_kicks and (war_day_num < 4 or is_live):
            kick_status = get_mid_war_kick_status(war_state)
            if kick_status:
                sections.append(kick_status["banner"])
                if kick_status["active"] and kick_pool:
                    tier1 = sorted(
                        [p for p in kick_pool if p["decks"] == 0 and p["logins"] >= SLACKER_MIN_LOGINS],
                        key=lambda x: (-x["logins"], x["combined_score"]),
                    )
                    tier2 = sorted(
                        [p for p in kick_pool if p["decks"] == 0 and p["logins"] < SLACKER_MIN_LOGINS],
                        key=lambda x: (x["combined_score"], -x["logins"]),
                    )
                    tier3 = sorted(
                        [p for p in kick_pool if p["decks"] > 0],
                        key=lambda x: (x["decks"], x["combined_score"], -x["logins"]),
                    )
                    ordered_kicks = (tier1 + tier2 + tier3)[:kick_status["kick_count"]]
                    suggested_kick_tags = [k["tag"] for k in ordered_kicks]
                    kick_lines = []
                    for i, k in enumerate(ordered_kicks, start=1):
                        reason_tag = (
                            f"Slacker: 0/4 & {k['logins']} logins"
                            if (k["decks"] == 0 and k["logins"] >= SLACKER_MIN_LOGINS)
                            else f"{k['decks']}/4 | Prev+Now: **{k['combined_score']}**"
                        )
                        kick_lines.append(
                            f"{i}. **{k['name']}** {k['badge']} (`{k['tag']}`) — {reason_tag}"
                        )
                    sections.append(
                        f"**🎯 Suggested Mid-War Kicks (Top {len(ordered_kicks)}):**\n"
                        f"*⚠️ Kick **one by one** after getting a replacement — do not kick all at once.*\n"
                        + "\n".join(kick_lines)
                    )

        legend = (
            "**⚔️ Skipped War Battles**\n"
            "*Sorted by: Decks Used ↑ → Logins ↓ → Current War Medals (`Now`, projected for late joiners) ↑ → Last War Medals (`Prev`) ↑*"
        )
        sections.append(legend)

        if logged_in_offenders:
            active_lines = [
                f"• **{o['name']}** {o['badge']} (`{o['tag']}`){' 🛡️ *Excused*' if o['excused_today'] else ''} — "
                f"**{o['logins']} {'login' if o['logins'] == 1 else 'logins'}** (Last: {o['last_seen_str']}) | "
                f"Skipped **{o['skipped']}** ({o['decks']}/4) | Now: {o['now_str']} | Prev: **{o['prev_medals_str']}**"
                for o in logged_in_offenders
            ]
            sections.append(f"**👀 Logged In & Skipped ({len(logged_in_offenders)}):**\n" + "\n".join(active_lines))

        if inactive_offenders:
            inactive_lines = [
                f"• **{o['name']}** {o['badge']} (`{o['tag']}`){' 🛡️ *Excused*' if o['excused_today'] else ''} — Last seen: {o['last_seen_date_str']} | "
                f"Skipped **{o['skipped']}** ({o['decks']}/4) | Now: {o['now_str']} | Prev: **{o['prev_medals_str']}**"
                for o in inactive_offenders
            ]
            sections.append(f"**💤 Did Not Log In Today ({len(inactive_offenders)}):**\n" + "\n".join(inactive_lines))

        desc = "\n\n".join(sections)

    # Record suggested kicks ONLY on real EOD reports (never pollute from mid-day /report)
    if not is_live:
        if suggested_kick_tags:
            war_state["mid_war_suggested_kicks"] = {
                "section_index": curr_sec,
                "war_day": war_day_num,
                "tags": suggested_kick_tags,
            }
        else:
            war_state.pop("mid_war_suggested_kicks", None)

    title = (
        f"⚡ Live Mid-Day War Day {war_day_num} — War Report"
        if is_live
        else f"📊 War Day {war_day_num} — EOD Report"
    )
    send_discord_embed(
        title=title,
        description=desc,
        color=0x3498DB,
        ping=not is_live and not skip_mid_war_kicks and war_day_num < 4,
    )


def _grade_and_post_eow(
    roster,
    socials,
    participants,
    war_end,
    total_war_days=4,
    deck_snapshot=None,
    excused_tags=None,
    excused_days_map=None,
    active_tags=None,
):
    war_start = war_end - timedelta(days=total_war_days)
    total_possible_decks = total_war_days * 4
    kick_thresh = round(KICK_THRESHOLD * total_war_days / 4)
    safe_thresh = round(SAFE_THRESHOLD * total_war_days / 4)
    elder_thresh = round(ELDER_SAFE_THRESHOLD * total_war_days / 4)
    excused_set = set(excused_tags or [])
    days_map = excused_days_map or {}

    evaluated = []
    skipped_late = []

    for tag, info in roster.items():
        badge, in_social = get_social_badge(tag, socials)
        role = info.get("role", "member")
        joined_at = parse_cr_time(info.get("joined_at"))
        is_active = active_tags is None or tag in active_tags

        if joined_at is None:
            eligible_days = set(range(1, total_war_days + 1))
        else:
            eligible_days = set()
            for d in range(1, total_war_days + 1):
                day_end = war_start + timedelta(days=d)
                cutoff = day_end - timedelta(minutes=BUFFER_MINUTES)
                if joined_at <= cutoff:
                    eligible_days.add(d)

        avail_days = len(eligible_days)
        if avail_days == 0:
            if is_active:
                skipped_late.append(
                    f"• **{info['name']}** ({format_role(role)}) {badge} (`{tag}`) — joined after Day {total_war_days} cutoff (kept `{info.get('status', 'Pending')}`)"
                )
            continue

        p_data = participants.get(tag, {"fame": 0, "decksUsed": 0})
        actual_medals = p_data.get("fame", 0)
        raw_api_decks = p_data.get("decksUsed", 0)

        snap = deck_snapshot.get(tag, info) if deck_snapshot is not None else info
        training_decks = snap.get("training_decks")
        if training_decks is not None:
            decks_used = max(0, raw_api_decks - training_decks)
        else:
            decks_used = min(snap.get("decks_used", 0), raw_api_decks)

        snap_daily_decks = dict(snap.get("daily_decks") or info.get("daily_decks") or {})
        raw_ex_days = sorted({int(d) for d in (days_map.get(tag) or []) if 1 <= int(d) <= 4}) if tag in excused_set else []
        if tag in excused_set and not raw_ex_days:
            applied_excused_days = sorted(eligible_days)
        else:
            applied_excused_days = sorted(set(raw_ex_days) & eligible_days)

        is_full_excuse = False
        if applied_excused_days:
            responsible_decks = 0
            for d in eligible_days:
                if d in applied_excused_days:
                    responsible_decks += min(4, max(0, int(snap_daily_decks.get(str(d), 0))))
                else:
                    responsible_decks += 4
            if responsible_decks <= 0:
                is_full_excuse = True
                graded_score = round(actual_medals * (total_war_days / avail_days))
                normalized_4d = round(actual_medals * (4 / avail_days))
            else:
                graded_score = round(actual_medals * (total_possible_decks / responsible_decks))
                normalized_4d = round(actual_medals * (16 / responsible_decks))
        else:
            responsible_decks = avail_days * 4
            graded_score = round(actual_medals * (total_war_days / avail_days))
            normalized_4d = round(actual_medals * (4 / avail_days))

        evaluated.append({
            "tag": tag,
            "name": info["name"],
            "role": role,
            "actual": actual_medals,
            "graded": graded_score,
            "normalized_4d": normalized_4d,
            "decks": decks_used,
            "avail_days": avail_days,
            "eligible_days": sorted(eligible_days),
            "daily_decks": snap_daily_decks,
            "responsible_decks": responsible_decks,
            "raw_ex_days": raw_ex_days,
            "applied_excused_days": applied_excused_days,
            "is_full_excuse": is_full_excuse,
            "badge": badge,
            "in_social": in_social,
            "is_active": is_active,
        })

    evaluated.sort(key=lambda x: (x["graded"], x["actual"], x["decks"]))

    kicks, demotes, holds, promotes, excused_lines, safes = [], [], [], [], [], []

    for e in evaluated:
        tag = e["tag"]
        role = e["role"]
        gr = e["graded"]
        is_active = e["is_active"]
        has_partial_excuse = bool(e["applied_excused_days"]) and not e["is_full_excuse"]

        if has_partial_excuse and e["responsible_decks"] < total_possible_decks:
            score_str = f"{e['actual']}→**{gr}**"
            if e["avail_days"] < total_war_days:
                bracket_str = f" [{e['avail_days']}/{total_war_days}d, {e['responsible_decks']}/{total_possible_decks} decks]"
            else:
                bracket_str = f" [{e['responsible_decks']}/{total_possible_decks} decks]"
        elif e["avail_days"] < total_war_days:
            score_str = f"{e['actual']}→**{gr}**"
            bracket_str = f" [{e['avail_days']}/{total_war_days}d]"
        else:
            score_str = f"**{gr}**"
            bracket_str = ""

        ex_days = e["raw_ex_days"]
        if ex_days:
            ex_suffix = " [Excused: All]" if ex_days == [1, 2, 3, 4] else f" [Excused: {','.join(f'D{d}' for d in ex_days)}]"
        else:
            ex_suffix = ""

        line = f"• **{e['name']}** ({format_role(role)}) {e['badge']} (`{tag}`) — {score_str} ({e['decks']} decks){bracket_str}{ex_suffix}"

        roster[tag].pop("prev_war_score", None)
        roster[tag].pop("prev_war_status", None)

        roster[tag]["last_war_score"] = e["normalized_4d"]
        roster[tag]["last_war_actual_score"] = e["actual"]
        roster[tag]["last_war_days"] = total_war_days
        roster[tag]["last_war_eligible_days"] = e["eligible_days"]
        roster[tag]["last_war_daily_decks"] = e["daily_decks"]
        roster[tag]["last_war_excused_days"] = ex_days
        roster[tag].pop("needs_vetting", None)
        roster[tag].pop("needs_safety_check", None)
        roster[tag].pop("vetting_queued_at", None)
        roster[tag].pop("vetting_delay_alerted", None)
        roster[tag].pop("partial_score", None)
        roster[tag].pop("partial_decks", None)

        if role == "leader":
            roster[tag]["status"] = "Green"
            if is_active:
                safes.append(line)
            continue

        if e["is_full_excuse"]:
            roster[tag]["status"] = "Green"
            roster[tag]["last_war_score"] = max(e["normalized_4d"], SAFE_THRESHOLD)
            if is_active:
                if role == "member" and e["in_social"] and e["actual"] >= elder_thresh:
                    promotes.append(line)
                else:
                    excused_lines.append(line)
            continue

        if role == "elder" and not e["in_social"]:
            if gr < kick_thresh:
                roster[tag]["status"] = "Red"
                if is_active:
                    kicks.append(line)
            elif gr >= elder_thresh or (e["decks"] >= e["responsible_decks"] and gr >= safe_thresh):
                roster[tag]["status"] = "Green"
                if is_active:
                    safes.append(line)
            else:
                roster[tag]["status"] = classify_score(gr, kick_thresh, safe_thresh)[0]
                if is_active:
                    demotes.append(line)
            continue

        if gr < kick_thresh:
            roster[tag]["status"] = "Red"
            if is_active:
                kicks.append(line)
        elif gr < safe_thresh:
            roster[tag]["status"] = "Orange"
            if is_active:
                holds.append(line)
        else:
            roster[tag]["status"] = "Green"
            if is_active:
                if role == "member" and e["in_social"] and e["actual"] >= elder_thresh:
                    promotes.append(line)
                else:
                    safes.append(line)

    if total_war_days == 3:
        eow_prefix = "End of War (Day 3 Finish)"
        eow_note = (
            f"*Day 3 Early Finish — Scaled thresholds: Kick < {kick_thresh} | Hold < {safe_thresh} | Elder ≥ {elder_thresh}.*\n"
            f"*Format: `Actual→Projected [Days / Responsible Decks]` for late joiners & partial-week excuses.*\n\n"
        )
    else:
        eow_prefix = "End of War"
        eow_note = "*Format: `Actual→Projected [Days / Responsible Decks]` for late joiners & partial-week excuses.*\n\n"

    pinged = False

    def post_eow_section(title, lines, color, actionable=True):
        nonlocal pinged
        if not lines:
            return
        should_ping = actionable and not pinged
        send_discord_embed(title, eow_note + "\n".join(lines), color, ping=should_ping)
        if should_ping:
            pinged = True

    post_eow_section(f"🔴 {eow_prefix} — KICK ({len(kicks)})", kicks, 0xE74C3C)
    post_eow_section(f"🟡 {eow_prefix} — DEMOTE TO MEMBER ({len(demotes)})", demotes, 0xF1C40F)
    post_eow_section(f"🟠 {eow_prefix} — HOLD ({len(holds)})", holds, 0xE67E22)
    post_eow_section(f"⬆️ {eow_prefix} — PROMOTE TO ELDER ({len(promotes)})", promotes, 0x3498DB)
    post_eow_section(f"🛡️ {eow_prefix} — EXCUSED ({len(excused_lines)})", excused_lines, 0x1ABC9C, actionable=False)
    post_eow_section(f"🟢 {eow_prefix} — SAFE ({len(safes)})", safes, 0x2ECC71, actionable=False)
    if skipped_late:
        send_discord_embed(
            f"⏳ {eow_prefix} — Joined Too Late to Grade ({len(skipped_late)})",
            "\n".join(skipped_late),
            0x95A5A6,
            ping=False,
        )

    return war_end, pinged


def post_end_of_war_verdict(
    roster,
    socials,
    now_ist,
    deck_snapshot=None,
    excused_tags=None,
    excused_days_map=None,
    active_tags=None,
):
    rlog = api_get(f"/clans/{encode_tag(CLAN_TAG)}/riverracelog?limit=1")
    if not rlog or not rlog.get("items"):
        print("[EOW DEFERRED] Failed to fetch riverracelog; will retry on next run.")
        return None, False

    latest = rlog["items"][0]
    war_end = parse_cr_time(latest.get("createdDate"))
    if not war_end or (now_ist - war_end) > timedelta(hours=EOW_FRESHNESS_HOURS):
        print(f"[EOW DEFERRED] Stale riverracelog (createdDate={latest.get('createdDate')}); will retry on next run.")
        return None, False

    participants = {}
    for standing in latest.get("standings", []):
        if standing["clan"]["tag"] == CLAN_TAG:
            for p in standing["clan"].get("participants", []):
                participants[p["tag"]] = p
            break

    return _grade_and_post_eow(
        roster,
        socials,
        participants,
        war_end,
        total_war_days=4,
        deck_snapshot=deck_snapshot,
        excused_tags=excused_tags,
        excused_days_map=excused_days_map,
        active_tags=active_tags,
    )


def post_early_end_of_war_verdict(
    roster,
    socials,
    race_resp,
    clan_finish_time,
    deck_snapshot=None,
    excused_tags=None,
    excused_days_map=None,
    active_tags=None,
):
    participants = {
        p["tag"]: {
            **p,
            "decksUsed": max(0, p.get("decksUsed", 0) - p.get("decksUsedToday", 0)),
        }
        for p in race_resp.get("clan", {}).get("participants", [])
    }
    return _grade_and_post_eow(
        roster,
        socials,
        participants,
        clan_finish_time,
        total_war_days=3,
        deck_snapshot=deck_snapshot,
        excused_tags=excused_tags,
        excused_days_map=excused_days_map,
        active_tags=active_tags,
    )


# ==========================================
# MANUAL SCORE ENTRY (FOR ROYALEAPI FALLBACK)
# ==========================================
def handle_manual_score(player_tag, raw_score):
    tag = player_tag.strip().upper()
    if not tag.startswith("#"):
        tag = "#" + tag

    score = round(raw_score)
    if score < 0 or score > MAX_WAR_MEDALS:
        send_discord_embed(
            title="❌ Invalid War Score",
            description=(
                f"Rejected score `{raw_score}` for `{tag}`.\n"
                f"Enter a realistic 4-day CW2 medal total between **0** and **{MAX_WAR_MEDALS}**."
            ),
            color=0xE74C3C,
            ping=False,
        )
        return

    now_ist = datetime.now(IST)
    now_ist_str = now_ist.isoformat(timespec="seconds")
    minis = load_minis()
    if tag in minis:
        label_note = f" ({minis[tag]})" if minis[tag] else ""
        send_discord_embed(
            title=f"🤖 Mini Account Ignored: {tag}",
            description=(
                f"`{tag}`{label_note} is listed in `data/minis.json`.\n"
                f"Mini accounts are excluded from `/score` and roster tracking."
            ),
            color=0x9B59B6,
            ping=False,
        )
        return

    roster = load_json(ROSTER_FILE, {})
    war_state = load_json(WAR_STATE_FILE, {})
    socials = load_json(SOCIALS_FILE, {})
    departed = load_json(DEPARTED_FILE, {})
    exit_history = load_json(EXIT_HISTORY_FILE, {})
    prune_exit_history(exit_history, war_state, now_ist)

    status, verdict, color = classify_score(score)
    rounded_note = f" *(rounded from {raw_score})*" if raw_score != score else ""

    # Case 1: Not in roster — check if they already left / were kicked recently
    if tag not in roster:
        dep = departed.get(tag)
        ex = exit_history.get(tag)
        if dep or ex:
            name = (dep or ex).get("name", tag)
            badge = get_social_badge(tag, socials)[0]
            left_dt = parse_cr_time((dep or ex).get("left_at"))
            left_str = fmt_ist_date(left_dt) if left_dt else "Recently"
            was_dep_pending = bool(dep and dep.get("status") == "Pending")
            was_ex_pending = bool(ex and ex.get("status_at_exit") == "Pending")
            prev_status = (dep or {}).get("status") or (ex or {}).get("status_at_exit") or "Unknown"

            cached_files = []
            if was_dep_pending:
                dep["last_war_score"] = score
                dep["status"] = status
                dep.pop("needs_vetting", None)
                dep.pop("vetting_queued_at", None)
                dep.pop("vetting_delay_alerted", None)
                dep.pop("partial_score", None)
                dep.pop("partial_decks", None)
                save_json(DEPARTED_FILE, departed)
                cached_files.append("departed")

            if ex and (was_dep_pending or was_ex_pending):
                apply_manual_score_to_exit_record(ex, score, status)
                save_json(EXIT_HISTORY_FILE, exit_history)
                cached_files.append("exit_history")

            if cached_files:
                appeal_note = (
                    f" (appeal now enforced in **{APPEALS_CHANNEL_NAME}**)"
                    if (ex and ex.get("appeal_required"))
                    else ""
                )
                action_note = (
                    f"✅ Saved **{score} medals**{rounded_note} ({verdict}) to exit history — "
                    f"no RoyaleAPI re-lookup needed if they rejoin{appeal_note}."
                )
            else:
                action_note = "No action needed — player is no longer on the active roster."

            send_discord_embed(
                title=f"🚪 Player Already Left / Kicked: {name}",
                description=(
                    f"**Player:** {name} {badge} (`{tag}`)\n"
                    f"**Left / Kicked:** {left_str}\n"
                    f"**Status at Exit:** `{prev_status}`\n"
                    f"{action_note}"
                ),
                color=0x95A5A6,
                ping=False,
            )
            return

        print(f"[ERROR] Player {tag} is not currently in roster.json.")
        send_discord_embed(
            title="❌ Player Not Found in Roster",
            description=(
                f"Could not record score for `{tag}` because they are not currently in `roster.json`.\n"
                f"Check for a tag typo (e.g. `0` vs `O`), or wait for the next scheduled poll if they just joined."
            ),
            color=0xE74C3C,
            ping=False,
        )
        return

    # Case 2: In roster.json, but check live API to catch 0–14 min instant leave/kick gap
    live_player = api_get(f"/players/{encode_tag(tag)}")
    if live_player is not None and (live_player.get("clan") or {}).get("tag") != CLAN_TAG:
        archived = roster.pop(tag)
        was_pending = archived.get("status") == "Pending"
        prev_status = archived.get("status", "Pending")
        name = archived.get("name", tag)
        badge = get_social_badge(tag, socials)[0]

        exit_rec = build_exit_record(tag, archived, war_state, now_ist, instant_detected=True)
        if was_pending:
            archived["last_war_score"] = score
            archived["status"] = status
            archived.pop("needs_vetting", None)
            archived.pop("vetting_queued_at", None)
            archived.pop("vetting_delay_alerted", None)
            archived.pop("partial_score", None)
            archived.pop("partial_decks", None)
            apply_manual_score_to_exit_record(exit_rec, score, status)

        archived["left_at"] = now_ist_str
        departed[tag] = archived
        exit_history[tag] = exit_rec
        remove_from_kick_lists(war_state, tag, remove_mid_war=True, remove_50_50=True)

        save_json(ROSTER_FILE, roster)
        save_json(DEPARTED_FILE, departed)
        save_json(EXIT_HISTORY_FILE, exit_history)
        save_json(WAR_STATE_FILE, war_state)

        if was_pending:
            appeal_note = (
                f" (appeal now enforced in **{APPEALS_CHANNEL_NAME}**)"
                if exit_rec.get("appeal_required")
                else ""
            )
            action_note = (
                f"✅ Saved **{score} medals**{rounded_note} ({verdict}) to exit history — "
                f"no RoyaleAPI re-lookup needed if they rejoin{appeal_note}."
            )
        else:
            action_note = "Archived from roster — score was not applied because they are no longer in the clan."

        send_discord_embed(
            title=f"🚪 Player Already Left / Kicked: {name}",
            description=(
                f"**Player:** {name} {badge} (`{tag}`)\n"
                f"**Left / Kicked:** Just now *(detected live before next poll)*\n"
                f"**Status at Exit:** `{prev_status}`\n"
                f"{action_note}"
            ),
            color=0x95A5A6,
            ping=False,
        )
        return

    # Case 3: Active clan member — record score and run 50/50 check only for Orange / Green
    roster[tag]["last_war_score"] = score
    roster[tag]["status"] = status
    roster[tag].pop("needs_vetting", None)
    roster[tag].pop("vetting_queued_at", None)
    roster[tag].pop("vetting_delay_alerted", None)
    roster[tag].pop("partial_score", None)
    roster[tag].pop("partial_decks", None)
    save_json(ROSTER_FILE, roster)

    war_state_dirty = False
    if status == "Green":
        war_state_dirty = remove_from_kick_lists(war_state, tag, remove_50_50=True)

    name = roster[tag]["name"]
    badge = get_social_badge(tag, socials)[0]
    send_discord_embed(
        title=f"📝 Manual Score Recorded: {name} — {verdict}",
        description=f"**Player:** {name} {badge} (`{tag}`)\n**Recorded Score:** **{score} medals**{rounded_note}\n**Assigned Category:** {verdict}",
        color=color,
    )

    if status in ("Orange", "Green"):
        members_resp = api_get(f"/clans/{encode_tag(CLAN_TAG)}/members")
        if members_resp and members_resp.get("items"):
            live_roster, live_count, active_minis = build_live_roster_for_50_check(
                roster, members_resp, war_state, minis=minis
            )
            if live_count >= 50:
                post_hold_kick_suggestion(
                    live_roster,
                    war_state,
                    socials,
                    name,
                    trigger_action="was updated via `/score`",
                    live_member_count=live_count,
                    active_minis=active_minis,
                )
                war_state_dirty = True
        elif len(roster) >= 50:
            post_hold_kick_suggestion(
                roster,
                war_state,
                socials,
                name,
                trigger_action="was updated via `/score`",
                live_member_count=len(roster),
            )
            war_state_dirty = True

    if war_state_dirty:
        save_json(WAR_STATE_FILE, war_state)


# ==========================================
# SOCIAL STATUS UPDATE + ELDER ELIGIBILITY CHECK
# ==========================================
def handle_social_update(player_tag, social_status):
    tag = player_tag.strip().upper()
    if not tag.startswith("#"):
        tag = "#" + tag

    normalized_status = VALID_SOCIAL_STATUSES.get(social_status.strip().lower())
    if not normalized_status:
        send_discord_embed(
            title="❌ Invalid Social Status",
            description=(
                f"Invalid status `{social_status}` for `{tag}`.\n"
                f"Allowed values: `None`, `Discord`, `Instagram`, `Both`."
            ),
            color=0xE74C3C,
            ping=False,
        )
        return

    socials = load_json(SOCIALS_FILE, {})
    roster = load_json(ROSTER_FILE, {})

    socials[tag] = normalized_status
    save_json(SOCIALS_FILE, socials)

    badge, in_social = get_social_badge(tag, socials)
    info = roster.get(tag)

    if not info:
        send_discord_embed(
            title=f"✅ Social Status Updated: {tag} {badge}",
            description=(
                f"**Player:** `{tag}`\n"
                f"**Social Status:** **{normalized_status}** {badge}\n"
                f"*(Not currently in `roster.json`; status saved and will apply automatically once synced.)*"
            ),
            color=0x2ECC71,
            ping=False,
        )
        return

    name = info["name"]
    role = info.get("role", "member")
    actual_score = info.get("last_war_actual_score")
    last_war_days = info.get("last_war_days", 4)
    elder_thresh = round(ELDER_SAFE_THRESHOLD * last_war_days / 4)

    if in_social and role == "member" and actual_score is not None and actual_score >= elder_thresh:
        day_note = " (3-day finish)" if last_war_days == 3 else ""
        send_discord_embed(
            title=f"⬆️ Eligible for Elder Promotion: {name}",
            description=(
                f"**Player:** {name} ({format_role(role)}) {badge} (`{tag}`)\n"
                f"**Social Status Updated:** **{normalized_status}** {badge}\n"
                f"**Last Completed War (Actual):** **{actual_score} medals** (≥ {elder_thresh}{day_note})\n"
                f"👉 Meets all requirements — ready to promote to **Elder** in-game!"
            ),
            color=0x3498DB,
            ping=True,
        )
    else:
        bonus, _ = get_social_priority(tag, socials)
        bonus_note = f" (+{bonus} 50/50 Hold priority active)" if bonus > 0 else ""
        send_discord_embed(
            title=f"✅ Social Status Updated: {name} {badge}",
            description=(
                f"**Player:** {name} ({format_role(role)}) (`{tag}`)\n"
                f"**Social Status:** **{normalized_status}** {badge}{bonus_note}"
            ),
            color=0x2ECC71,
            ping=False,
        )


# ==========================================
# ON-DEMAND APPLICANT VETTING (PRE-JOIN)
# ==========================================
def handle_vet_applicant(player_tag, committed=False):
    tag = player_tag.strip().upper()
    if not tag.startswith("#"):
        tag = "#" + tag

    player = api_get(f"/players/{encode_tag(tag)}")
    if not player:
        send_discord_embed(
            title="❌ Applicant Not Found",
            description=f"Could not find a Clash Royale player with tag `{tag}`.",
            color=0xE74C3C,
        )
        return

    now_ist = datetime.now(IST)
    minis = load_minis()
    roster = load_json(ROSTER_FILE, {})
    war_state = load_json(WAR_STATE_FILE, {})
    exit_history = load_json(EXIT_HISTORY_FILE, {})
    prune_exit_history(exit_history, war_state, now_ist)

    p_tag = player["tag"]
    p_name = player["name"]
    live_clan_tag = (player.get("clan") or {}).get("tag")

    in_clan_warning = None
    mini_warning = None
    if p_tag in minis:
        label_note = f" — {minis[p_tag]}" if minis[p_tag] else ""
        mini_warning = f"🤖 **Listed Mini Account** (`data/minis.json`{label_note}) — ignored automatically on join."
    exit_rec = exit_history.get(p_tag)

    if p_tag in roster:
        if live_clan_tag == CLAN_TAG:
            curr_status = roster[p_tag].get("status", "Pending")
            curr_score = roster[p_tag].get("last_war_score")
            score_txt = f"{curr_score} medals" if curr_score is not None else "Unvetted"
            in_clan_warning = (
                f"⚠️ **ALREADY IN CLAN:** Currently on roster as **{curr_status}** ({score_txt}). "
                f"Verify before tapping **Approve & Set Safe** (use **{APPEALS_CHANNEL_NAME}** for war excuses)."
            )
        else:
            exit_rec = build_exit_record(p_tag, roster[p_tag], war_state, now_ist, instant_detected=True)

    if committed:
        raw_battles = api_get(f"/players/{encode_tag(tag)}/battlelog")
        if raw_battles is None:
            send_discord_embed(
                title=f"⚠️ Safety Check Interrupted: {p_name}",
                description=f"Temporary API error while fetching battlelog for `{p_tag}`. Please retry.",
                color=0xE67E22,
                ping=False,
            )
            return

        battles, skipped_battles = filter_valid_battles(raw_battles, p_tag)
        skipped_note = (
            f"\nℹ️ **Battlelog Notice:** Skipped **{skipped_battles}** empty/malformed battle "
            f"{'entry' if skipped_battles == 1 else 'entries'} returned by Supercell."
            if skipped_battles > 0
            else ""
        )

        warning_lines = []
        info_lines = []
        appeal_alert = False

        if mini_warning:
            info_lines.append(mini_warning)
        if in_clan_warning:
            warning_lines.append(in_clan_warning)
        if exit_rec:
            banner = format_exit_history_banner(exit_rec, mode="committed")
            if exit_rec.get("appeal_required") and not exit_rec.get("appeal_approved"):
                appeal_alert = True
                warning_lines.append(banner)
            else:
                info_lines.append(banner)

        decks_elsewhere = check_today_war_decks_elsewhere(battles, war_state, player_tag=p_tag)
        if decks_elsewhere > 0:
            warning_lines.append(
                f"⚠️ **War Deck Alert:** Already used **{decks_elsewhere}/4** war deck(s) in another clan today!"
            )
        spy_alerts = check_opponent_spy(p_tag, battles, war_state)
        warning_lines.extend(spy_alerts)

        if warning_lines:
            if spy_alerts:
                title_prefix = "🚨 SPY ALERT"
                color = 0xE74C3C
            elif appeal_alert:
                title_prefix = "🚨 APPEAL REQUIRED"
                color = 0xE74C3C
            elif in_clan_warning:
                title_prefix = "⚠️ ALREADY IN CLAN"
                color = 0xE67E22
            else:
                title_prefix = "⚠️ War Deck Alert"
                color = 0xE67E22

            send_discord_embed(
                title=f"{title_prefix} — Committed Applicant: {p_name}",
                description=(
                    f"**Player:** {p_name} (`{p_tag}`)\n"
                    f"**Commitment:** ✅ Confirmed ({SAFE_THRESHOLD}+ medals)\n\n"
                    + "\n\n".join(warning_lines)
                    + (("\n\n" + "\n".join(info_lines)) if info_lines else "")
                    + skipped_note
                ),
                color=color,
            )
        else:
            info_block = ("\n\n" + "\n".join(info_lines)) if info_lines else ""
            send_discord_embed(
                title=f"✅ Clear to Accept (Committed): {p_name}",
                description=(
                    f"**Player:** {p_name} (`{p_tag}`)\n"
                    f"**Spy Check:** ✅ Clean\n"
                    f"**Today's War Decks:** ✅ Clean (0/4 used elsewhere)\n"
                    f"**Commitment:** ✅ Confirmed ({SAFE_THRESHOLD}+ medals)"
                    f"{info_block}"
                    f"{skipped_note}\n\n"
                    f"👉 Accept in-game and tap **✅ Approve & Set Safe** in `#join-requests`."
                ),
                color=0x2ECC71,
            )
        return

    war_start, war_end, target_season, target_section = get_last_completed_war_window()
    if not war_start:
        send_discord_embed(
            title="⚠️ Applicant Vetting Unavailable",
            description=f"Temporary API error while fetching war window for `{tag}`. Please retry `/vet` in a minute.",
            color=0xE67E22,
            ping=False,
        )
        return

    extra_warnings = [w for w in (mini_warning, in_clan_warning) if w] or None
    _, _, retry_needed, _ = vet_new_joiner(
        {"tag": p_tag, "name": p_name},
        war_start,
        war_end,
        target_season,
        target_section,
        war_state=war_state,
        is_applicant=True,
        exit_record=exit_rec,
        extra_warnings=extra_warnings,
    )
    if retry_needed:
        send_discord_embed(
            title=f"⚠️ Applicant Vetting Interrupted: {p_name}",
            description=f"Temporary API error while fetching battle/war history for `{p_tag}`. Please retry `/vet` in a minute.",
            color=0xE67E22,
            ping=False,
        )


def handle_approve_joiner(player_tag, social_source="discord"):
    """Approve a committed applicant: set Green (>= SAFE_THRESHOLD) & sync Discord/Instagram social status."""
    tag = player_tag.strip().upper()
    if not tag.startswith("#"):
        tag = "#" + tag

    minis = load_minis()
    if tag in minis:
        label_note = f" ({minis[tag]})" if minis[tag] else ""
        send_discord_embed(
            title=f"🤖 Mini Account Ignored: {tag}",
            description=(
                f"`{tag}`{label_note} is listed in `data/minis.json`.\n"
                f"Mini accounts do not need `#join-requests` approval and are ignored automatically on join."
            ),
            color=0x9B59B6,
            ping=False,
        )
        return

    now_ist = datetime.now(IST)
    now_ist_str = now_ist.isoformat(timespec="seconds")
    roster = load_json(ROSTER_FILE, {})
    war_state = load_json(WAR_STATE_FILE, {})
    socials = load_json(SOCIALS_FILE, {})
    departed = load_json(DEPARTED_FILE, {})
    exit_history = load_json(EXIT_HISTORY_FILE, {})

    badge = sync_social_status(tag, socials, social_source)
    proxy_note = " *(Instagram proxy)*" if (social_source or "").strip().lower() == "instagram" else ""

    # Guard against 0–15 min instant leave/kick gap before next poll
    still_in_clan = tag in roster
    if still_in_clan:
        live_player = api_get(f"/players/{encode_tag(tag)}")
        if live_player and (live_player.get("clan") or {}).get("tag") != CLAN_TAG:
            archived = roster.pop(tag)
            exit_rec = build_exit_record(tag, archived, war_state, now_ist, instant_detected=True)
            exit_rec["appeal_approved"] = True
            exit_rec["appeal_approved_at"] = now_ist_str
            exit_history[tag] = exit_rec
            archived["left_at"] = now_ist_str
            departed[tag] = archived
            remove_from_kick_lists(war_state, tag, remove_mid_war=True, remove_50_50=True)
            save_json(ROSTER_FILE, roster)
            still_in_clan = False

    if tag in exit_history:
        exit_history[tag]["appeal_approved"] = True
        exit_history[tag]["appeal_approved_at"] = now_ist_str
        save_json(EXIT_HISTORY_FILE, exit_history)

    if still_in_clan:
        roster[tag]["status"] = "Green"
        roster[tag]["last_war_score"] = max(roster[tag].get("last_war_score") or 0, SAFE_THRESHOLD)
        roster[tag].pop("needs_vetting", None)
        roster[tag].pop("vetting_queued_at", None)
        roster[tag].pop("vetting_delay_alerted", None)
        roster[tag].pop("partial_score", None)
        roster[tag].pop("partial_decks", None)
        save_json(ROSTER_FILE, roster)

        war_state_dirty = remove_from_kick_lists(war_state, tag, remove_50_50=True)

        name = roster[tag]["name"]
        saved_score = roster[tag]["last_war_score"]
        send_discord_embed(
            title=f"✅ Committed Joiner Approved: {name}",
            description=(
                f"**Player:** {name} {badge} (`{tag}`){proxy_note}\n"
                f"**Assigned Status:** 🟢 Green (**{saved_score} medals** — protected from this week's 50/50 kick list)"
            ),
            color=0x2ECC71,
            ping=False,
        )

        members_resp = api_get(f"/clans/{encode_tag(CLAN_TAG)}/members")
        if members_resp and members_resp.get("items"):
            live_roster, live_count, active_minis = build_live_roster_for_50_check(roster, members_resp, war_state)
            if live_count >= 50:
                post_hold_kick_suggestion(
                    live_roster,
                    war_state,
                    socials,
                    name,
                    trigger_action="was approved via `#join-requests`",
                    live_member_count=live_count,
                    active_minis=active_minis,
                )
                war_state_dirty = True
        elif len(roster) >= 50:
            post_hold_kick_suggestion(
                roster,
                war_state,
                socials,
                name,
                trigger_action="was approved via `#join-requests`",
                live_member_count=len(roster),
            )
            war_state_dirty = True

        if war_state_dirty:
            save_json(WAR_STATE_FILE, war_state)
        return

    if tag in departed:
        departed[tag]["status"] = "Green"
        departed[tag]["last_war_score"] = max(departed[tag].get("last_war_score") or 0, SAFE_THRESHOLD)
        departed[tag].pop("needs_vetting", None)
        departed[tag].pop("vetting_queued_at", None)
        departed[tag].pop("vetting_delay_alerted", None)
        departed[tag].pop("partial_score", None)
        departed[tag].pop("partial_decks", None)
        save_json(DEPARTED_FILE, departed)

    preapproved = war_state.setdefault("preapproved_joiners", {})
    preapproved[tag] = {
        "approved_at": now_ist_str,
        "expires_at": (now_ist + timedelta(hours=72)).isoformat(timespec="seconds"),
        "status": "Green",
        "score": SAFE_THRESHOLD,
        "preserve_higher": True,
    }
    save_json(WAR_STATE_FILE, war_state)

    send_discord_embed(
        title=f"✅ Committed Joiner Pre-Approved (72h): {tag}",
        description=(
            f"**Player:** `{tag}` {badge}{proxy_note}\n"
            f"**Protection:** Automatically set to 🟢 **Green ({SAFE_THRESHOLD}+ medals)** on join *(skips medal vetting & 50/50 kick list)*."
        ),
        color=0x2ECC71,
        ping=False,
    )


def handle_excuse_player(player_tag, days_str, war_week_str="", social_source="discord"):
    """Record a date-scoped missed-war excuse or approve a kicked-member appeal."""
    tag = player_tag.strip().upper()
    if not tag.startswith("#"):
        tag = "#" + tag

    minis = load_minis()
    if tag in minis:
        label_note = f" ({minis[tag]})" if minis[tag] else ""
        send_discord_embed(
            title=f"🤖 Mini Account Ignored: {tag}",
            description=(
                f"`{tag}`{label_note} is listed in `data/minis.json`.\n"
                f"Mini accounts are excluded from war excuses, appeals, and roster tracking."
            ),
            color=0x9B59B6,
            ping=False,
        )
        return

    days = sorted({
        int(d.strip())
        for d in (days_str or "").split(",")
        if d.strip().isdigit() and 1 <= int(d.strip()) <= 4
    })
    if not days:
        days = [1, 2, 3, 4]

    now_ist = datetime.now(IST)
    now_ist_str = now_ist.isoformat(timespec="seconds")
    roster = load_json(ROSTER_FILE, {})
    war_state = load_json(WAR_STATE_FILE, {})
    socials = load_json(SOCIALS_FILE, {})
    departed = load_json(DEPARTED_FILE, {})
    exit_history = load_json(EXIT_HISTORY_FILE, {})
    prune_exit_history(exit_history, war_state, now_ist)

    was_in_roster = tag in roster
    in_departed = tag in departed
    in_exit_history = tag in exit_history

    # Always verify live membership so 0–15 min instant kicks & instant rejoins route accurately
    live_player = api_get(f"/players/{encode_tag(tag)}")
    if live_player is not None:
        in_clan = (live_player.get("clan") or {}).get("tag") == CLAN_TAG
    else:
        in_clan = was_in_roster

    if was_in_roster and not in_clan:
        archived = roster.pop(tag)
        exit_history[tag] = build_exit_record(tag, archived, war_state, now_ist, instant_detected=True)
        archived["left_at"] = now_ist_str
        departed[tag] = archived
        remove_from_kick_lists(war_state, tag, remove_mid_war=True, remove_50_50=True)
        save_json(ROSTER_FILE, roster)
        in_departed = True
        in_exit_history = True

    if not in_clan and not in_departed and not in_exit_history:
        if live_player:
            extra = f"Supercell matches `{tag}` to **{live_player['name']}**, who is not in the clan or recent 2-week exit history."
        else:
            extra = f"No Clash Royale player was found for `{tag}`."
        send_discord_embed(
            title=f"❌ Excuse / Appeal Not Applied — Player Not Found ({tag})",
            description=(
                f"{extra}\n"
                f"Check for a 1-digit tag typo (e.g. `0` vs `O`) and ask the member to resubmit with the exact tag."
            ),
            color=0xE74C3C,
            ping=True,
        )
        return

    # Auto-sync social status according to submission source (Discord vs. Instagram proxy)
    badge = sync_social_status(tag, socials, social_source)
    proxy_note = " *(Instagram proxy)*" if (social_source or "").strip().lower() == "instagram" else ""

    if tag in roster:
        name = roster[tag]["name"]
    elif live_player:
        name = live_player["name"]
    elif tag in departed:
        name = departed[tag].get("name", tag)
    else:
        name = exit_history[tag].get("name", tag)

    curr_thu = get_current_cycle_thursday(war_state, now_ist)
    curr_thu_str = curr_thu.isoformat()
    prev_thu_str = (curr_thu - timedelta(days=7)).isoformat()
    chosen_week_d = parse_ymd(war_week_str)
    chosen_week_str = chosen_week_d.isoformat() if chosen_week_d else ""
    week_label = fmt_war_week_label(chosen_week_str) if chosen_week_str else fmt_war_week_label(curr_thu_str)
    days_label = "All Battle Days (1–4)" if days == [1, 2, 3, 4] else ", ".join(f"Day {d}" for d in days)

    in_pending_eow = bool(war_state.get("pending_eow"))
    is_training = war_state.get("period_type") == "training"
    is_early_done = is_early_war_finished(war_state)
    is_active_battle = war_state.get("period_type") in WAR_PERIOD_TYPES and not is_early_done

    def compute_outside_exit_outcome():
        """Compute recalculated status/score for a kicked/left member from exit_history + departed."""
        ex_rec = exit_history.get(tag) or {}
        dep_rec = departed.get(tag) or {}
        phase_type = ex_rec.get("phase_type")
        is_mid_war = phase_type == "battle_day"
        is_same_active_war = (
            is_active_battle
            and is_mid_war
            and ex_rec.get("appeal_war_week") == curr_thu_str
            and (not chosen_week_str or chosen_week_str == curr_thu_str)
        )

        if is_same_active_war:
            pre_score = ex_rec.get("pre_war_score")
            if pre_score is None:
                pre_score = dep_rec.get("last_war_score")
            if pre_score is not None and pre_score >= KICK_THRESHOLD:
                restored_status = classify_score(pre_score)[0]
                return {
                    "mode": "same_active_war",
                    "status": restored_status,
                    "score": pre_score,
                    "graded_score": pre_score,
                    "merged_excused": sorted(set(ex_rec.get("excused_days") or []) | set(days)),
                    "merged_label": days_label,
                    "is_same_active_war": True,
                }
            return {
                "mode": "same_active_war_default",
                "status": "Green",
                "score": SAFE_THRESHOLD,
                "graded_score": SAFE_THRESHOLD,
                "merged_excused": sorted(set(ex_rec.get("excused_days") or []) | set(days)),
                "merged_label": days_label,
                "is_same_active_war": True,
            }

        # Pull saved war breakdown from exit_history (falling back to departed for legacy pre-update exits)
        if is_mid_war:
            actual_sc = ex_rec.get("actual_score")
            war_d = ex_rec.get("war_days") or ex_rec.get("eval_days") or 4
            elig_d = ex_rec.get("eligible_days")
            daily_dk = ex_rec.get("daily_decks")
            ex_days = ex_rec.get("excused_days")
            fb_sc = None
        else:
            actual_sc = ex_rec.get("actual_score")
            if actual_sc is None:
                actual_sc = dep_rec.get("last_war_actual_score")
            war_d = ex_rec.get("war_days") or ex_rec.get("eval_days") or dep_rec.get("last_war_days") or 4
            elig_d = ex_rec.get("eligible_days") or dep_rec.get("last_war_eligible_days") or list(range(1, war_d + 1))
            daily_dk = ex_rec.get("daily_decks") or dep_rec.get("last_war_daily_decks") or {}
            ex_days = ex_rec.get("excused_days") if "excused_days" in ex_rec else (dep_rec.get("last_war_excused_days") or [])
            fb_sc = ex_rec.get("projected_score")
            if fb_sc is None:
                fb_sc = dep_rec.get("last_war_score")

        proj = calculate_appeal_projection(
            actual_score=actual_sc,
            war_days=war_d,
            eligible_days=elig_d,
            daily_decks=daily_dk,
            existing_excused_days=ex_days,
            appeal_days=days,
            fallback_score=fb_sc,
            is_mid_war_exit=is_mid_war,
        )
        proj["is_same_active_war"] = False
        return proj

    def format_outcome_line(proj):
        mode = proj["mode"]
        st = proj["status"]
        sc = proj["score"]
        st_badge = {"Green": "🟢 Green (Safe)", "Orange": "🟠 Orange (Hold)", "Red": "🔴 Red (Kick)"}.get(st, st)
        if mode == "projected":
            resp_d = proj["responsible_decks"]
            tot_d = proj["total_possible_decks"]
            gr = proj["graded_score"]
            act = proj["actual_score"]
            if proj.get("is_mid_war_exit"):
                return (
                    f"{act}→**{gr} medals** [{resp_d} responsible decks before exit] → **{st_badge}**"
                )
            norm_note = f" *(4-day eq: **{sc}**)*" if proj["war_days"] == 3 else ""
            return f"{act}→**{gr} medals** [{resp_d}/{tot_d} responsible decks]{norm_note} → **{st_badge}**"
        if mode == "same_active_war":
            return f"Restored pre-war score (**{sc} medals**) → **{st_badge}** *(EOW will project this war)*"
        if mode == "same_active_war_default":
            return f"1-week Safe pass (**{sc} medals**) → **{st_badge}** *(EOW will project this war)*"
        if mode == "fallback_prior":
            return f"Retained recorded score (**{sc} medals**) → **{st_badge}**"
        return f"0 responsible decks — 1-week Safe pass (**{sc} medals**) → **{st_badge}**"

    def get_exit_display_week_label():
        ex_rec = exit_history.get(tag) or {}
        ex_war_wk = ex_rec.get("appeal_war_week")
        ex_war_lbl = ex_rec.get("appeal_war_week_label") or (fmt_war_week_label(ex_war_wk) if ex_war_wk else "")
        if ex_war_wk and chosen_week_str and ex_war_wk != chosen_week_str:
            return f"{ex_war_lbl} *(selected: {week_label})*"
        return ex_war_lbl or week_label

    # Branch A: Recently kicked / left member appealing from outside the clan
    if not in_clan:
        proj = compute_outside_exit_outcome()
        assigned_status = proj["status"]
        assigned_score = proj["score"]
        outcome_line = format_outcome_line(proj)
        eff_days_label = proj.get("merged_label") or days_label
        display_week_label = get_exit_display_week_label()

        # Scenario 1C: Recalculated score still Red -> block rejoin pass & show #join-requests eligibility date
        if assigned_status == "Red":
            eligible_label = get_join_requests_eligible_label(
                exit_history.get(tag),
                departed.get(tag),
                now_ist,
            )
            send_discord_embed(
                title=f"🚫 Kick Appeal Blocked — Projected Score Still Red: {name}",
                description=(
                    f"**Player:** {name} {badge} (`{tag}`){proxy_note}\n"
                    f"**Appealed War Week:** {display_week_label} ({eff_days_label})\n"
                    f"**Deck-Adjusted Score:** {outcome_line} *(minimum **{proj['kick_thresh']}** required)*\n"
                    f"**Rejoin Pass:** ❌ **Blocked automatically** — exit history restriction remains active (no 72h pass granted).\n"
                    f"👉 Ask them to apply via **`#join-requests`** once eligible on **{eligible_label}**."
                ),
                color=0xE74C3C,
                ping=True,
            )
            return

        if tag in exit_history:
            exit_history[tag]["appeal_approved"] = True
            exit_history[tag]["appeal_approved_at"] = now_ist_str
            exit_history[tag]["excused_days"] = proj.get("merged_excused") or days
            save_json(EXIT_HISTORY_FILE, exit_history)

        if tag in departed:
            departed[tag]["status"] = assigned_status
            departed[tag]["last_war_score"] = assigned_score
            if not proj.get("is_same_active_war"):
                departed[tag]["last_war_excused_days"] = proj.get("merged_excused") or days
            departed[tag].pop("needs_vetting", None)
            departed[tag].pop("vetting_queued_at", None)
            departed[tag].pop("vetting_delay_alerted", None)
            departed[tag].pop("partial_score", None)
            departed[tag].pop("partial_decks", None)
            save_json(DEPARTED_FILE, departed)

        preapproved = war_state.setdefault("preapproved_joiners", {})
        preapproved[tag] = {
            "approved_at": now_ist_str,
            "expires_at": (now_ist + timedelta(hours=72)).isoformat(timespec="seconds"),
            "status": assigned_status,
            "score": assigned_score,
            "preserve_higher": False,
        }

        extra_excuse_note = ""
        if (proj.get("is_same_active_war") or (chosen_week_str == curr_thu_str and is_active_battle)):
            excused = war_state.setdefault("excused_players", {})
            curr_sec = war_state.get("section_index")
            existing_days = set(excused[tag].get("days", [])) if (tag in excused and excused[tag].get("section_index") == curr_sec) else set()
            merged_days = sorted(existing_days | set(days))
            excused[tag] = {
                "days": merged_days,
                "section_index": curr_sec,
                "war_week": curr_thu_str,
                "excused_at": now_ist_str,
            }
            extra_excuse_note = f"\n**Current War Excuse:** Protected for {days_label} on rejoin (EOW will project remaining decks)."
        elif chosen_week_d and chosen_week_d > curr_thu:
            sched = war_state.setdefault("scheduled_excuses", {}).setdefault(chosen_week_str, {})
            existing_days = set((sched.get(tag) or {}).get("days", []))
            sched[tag] = {
                "days": sorted(existing_days | set(days)),
                "excused_at": now_ist_str,
            }
            extra_excuse_note = f"\n**Future War Excuse:** Scheduled for **{week_label}** ({days_label})."

        save_json(WAR_STATE_FILE, war_state)

        safety = run_joiner_safety_check(tag, war_state)
        safety_warnings = safety["warning_lines"]
        skipped_note = (
            f"\nℹ️ **Battlelog Notice:** Skipped **{safety['skipped_battles']}** empty/malformed battle "
            f"{'entry' if safety['skipped_battles'] == 1 else 'entries'} returned by Supercell."
            if safety["skipped_battles"] > 0
            else ""
        )

        status_emoji = "🟢" if assigned_status == "Green" else "🟠"
        pass_label = "72h Safe Rejoin Pass" if assigned_status == "Green" else "72h Hold Rejoin Pass"

        if safety_warnings:
            if safety["spy_alerts"]:
                embed_title = f"🚨 SPY ALERT — Kick Appeal Approved (72h Pass): {name}"
                embed_color = 0xE74C3C
                action_line = (
                    "👉 **Verify spy alert before accepting in-game!** "
                    f"Appeal & 72h {assigned_status} pass were saved — reject their in-game request (or kick) if unauthorized."
                )
            else:
                embed_title = f"⚠️ War Deck Alert — Kick Appeal Approved (72h Pass): {name}"
                embed_color = 0xE67E22
                action_line = (
                    "👉 **Warning:** Already used war deck(s) elsewhere today — consider waiting until next Battle Day reset "
                    f"before accepting in-game (appeal & 72h {assigned_status} pass saved)."
                )
            safety_block = "\n\n" + "\n".join(safety_warnings) + skipped_note + "\n\n"
            should_ping = True
        else:
            embed_title = f"🛡️ Kick Appeal Approved ({pass_label}): {name}"
            embed_color = 0x2ECC71 if assigned_status == "Green" else 0xE67E22
            action_line = "👉 Clear to accept in-game (no separate `#join-requests` card needed)."
            if safety["api_failed"]:
                safety_block = "\n**Safety Check:** ⚠️ Temporary `/battlelog` API error — will re-check automatically on join.\n"
            else:
                safety_block = f"\n**Safety Check:** ✅ Spy Check Clean | Today's War Decks: 0/4 used elsewhere{skipped_note}\n"
            should_ping = False

        send_discord_embed(
            title=embed_title,
            description=(
                f"**Player:** {name} {badge} (`{tag}`){proxy_note}\n"
                f"**Appealed War Week:** {display_week_label} ({eff_days_label})\n"
                f"**Projected Rejoin Rating:** {outcome_line}\n"
                f"**Rejoin Status:** Unappealed exit cleared + {status_emoji} **{assigned_status} ({assigned_score} medals)** auto-applied on rejoin for 72h.{extra_excuse_note}"
                f"{safety_block}"
                f"{action_line}"
            ),
            color=embed_color,
            ping=should_ping,
        )
        return

    # Branch B: Active clan member
    if tag not in roster:
        # Just rejoined live 0–15 min before next poll: evaluate their exit projection before approving
        proj = compute_outside_exit_outcome()
        assigned_status = proj["status"]
        assigned_score = proj["score"]
        outcome_line = format_outcome_line(proj)
        eff_days_label = proj.get("merged_label") or days_label
        display_week_label = get_exit_display_week_label()

        if assigned_status == "Red":
            eligible_label = get_join_requests_eligible_label(
                exit_history.get(tag),
                departed.get(tag),
                now_ist,
            )
            send_discord_embed(
                title=f"🚫 Kick Appeal Blocked — Projected Score Still Red: {name}",
                description=(
                    f"**Player:** {name} {badge} (`{tag}`){proxy_note}\n"
                    f"**Appealed War Week:** {display_week_label} ({eff_days_label})\n"
                    f"**Deck-Adjusted Score:** {outcome_line} *(minimum **{proj['kick_thresh']}** required)*\n"
                    f"**Status:** ❌ **Blocked automatically** (player already rejoined in-game — please kick and ask them to apply via **`#join-requests`** once eligible on **{eligible_label}**)."
                ),
                color=0xE74C3C,
                ping=True,
            )
            return

        if tag in exit_history and exit_history[tag].get("appeal_required") and not exit_history[tag].get("appeal_approved"):
            exit_history[tag]["appeal_approved"] = True
            exit_history[tag]["appeal_approved_at"] = now_ist_str
            exit_history[tag]["excused_days"] = proj.get("merged_excused") or days
            save_json(EXIT_HISTORY_FILE, exit_history)

        if tag in departed:
            departed[tag]["status"] = assigned_status
            departed[tag]["last_war_score"] = assigned_score
            if not proj.get("is_same_active_war"):
                departed[tag]["last_war_excused_days"] = proj.get("merged_excused") or days
            departed[tag].pop("needs_vetting", None)
            departed[tag].pop("vetting_queued_at", None)
            departed[tag].pop("vetting_delay_alerted", None)
            departed[tag].pop("partial_score", None)
            departed[tag].pop("partial_decks", None)
            save_json(DEPARTED_FILE, departed)

        preapproved = war_state.setdefault("preapproved_joiners", {})
        preapproved[tag] = {
            "approved_at": now_ist_str,
            "expires_at": (now_ist + timedelta(hours=72)).isoformat(timespec="seconds"),
            "status": assigned_status,
            "score": assigned_score,
            "preserve_higher": False,
        }
        save_json(WAR_STATE_FILE, war_state)

        # If this was a post-EOW / ended-war appeal for an instant rejoiner, finish cleanly now
        if not proj.get("is_same_active_war") and not (chosen_week_d and chosen_week_d > curr_thu):
            status_emoji = "🟢" if assigned_status == "Green" else "🟠"
            send_discord_embed(
                title=f"🛡️ Kick Appeal Approved (Synced on Next Poll): {name}",
                description=(
                    f"**Player:** {name} {badge} (`{tag}`){proxy_note}\n"
                    f"**Appealed War Week:** {display_week_label} ({eff_days_label})\n"
                    f"**Projected Rejoin Rating:** {outcome_line}\n"
                    f"**Roster Status:** Unappealed exit cleared + {status_emoji} **{assigned_status} ({assigned_score} medals)** will sync on the next poll."
                ),
                color=0x2ECC71 if assigned_status == "Green" else 0xE67E22,
                ping=False,
            )
            return
    elif tag in exit_history and exit_history[tag].get("appeal_required") and not exit_history[tag].get("appeal_approved"):
        exit_history[tag]["appeal_approved"] = True
        exit_history[tag]["appeal_approved_at"] = now_ist_str
        save_json(EXIT_HISTORY_FILE, exit_history)

    if chosen_week_d:
        is_previous_or_ended = (
            (is_training and chosen_week_d <= parse_ymd(prev_thu_str))
            or (is_early_done and chosen_week_d <= curr_thu)
            or (is_active_battle and chosen_week_d < curr_thu)
        )
        is_future_week = (
            (is_early_done and chosen_week_d > curr_thu)
            or (is_active_battle and chosen_week_d > curr_thu)
            or (is_training and chosen_week_d > curr_thu)
        )
    else:
        is_future_week = False
        is_previous_or_ended = (
            in_pending_eow
            or is_early_done
            or (is_training and tag in roster and roster[tag].get("status") in ("Red", "Orange"))
        )

    if is_previous_or_ended:
        if in_pending_eow and (not chosen_week_d or chosen_week_str == prev_thu_str):
            pending_tags = set(war_state["pending_eow"].get("excused_tags") or [])
            pending_tags.add(tag)
            war_state["pending_eow"]["excused_tags"] = sorted(pending_tags)
            p_days_map = war_state["pending_eow"].setdefault("excused_days_map", {})
            existing_p_days = set(p_days_map.get(tag) or [])
            merged_p_days = sorted(existing_p_days | set(days))
            p_days_map[tag] = merged_p_days
            remove_from_kick_lists(war_state, tag, remove_mid_war=True, remove_50_50=True)
            save_json(WAR_STATE_FILE, war_state)
            merged_p_label = (
                "All Battle Days (1–4)"
                if merged_p_days == [1, 2, 3, 4]
                else ", ".join(f"Day {d}" for d in merged_p_days)
            )
            send_discord_embed(
                title=f"🛡️ Missed War Excuse Approved (Pending EOW): {name}",
                description=(
                    f"**Player:** {name} {badge} (`{tag}`){proxy_note}\n"
                    f"**War Week:** {week_label} ({merged_p_label})\n"
                    f"**EOW & 50/50:** Added to pending End-of-War excuse list (deck-adjusted projection will apply at EOW)."
                ),
                color=0x2ECC71,
                ping=False,
            )
            return

        if tag in roster:
            war_days = roster[tag].get("last_war_days", 4)
            proj = calculate_appeal_projection(
                actual_score=roster[tag].get("last_war_actual_score"),
                war_days=war_days,
                eligible_days=roster[tag].get("last_war_eligible_days") or list(range(1, war_days + 1)),
                daily_decks=roster[tag].get("last_war_daily_decks") or {},
                existing_excused_days=roster[tag].get("last_war_excused_days") or [],
                appeal_days=days,
                fallback_score=roster[tag].get("last_war_score"),
                is_mid_war_exit=False,
            )
            roster[tag]["last_war_excused_days"] = proj["merged_excused"]
            merged_ex_label = proj["merged_label"]

            if roster[tag].get("status") == "Green" and proj["status"] != "Green":
                final_status = "Green"
                final_4d = max(roster[tag].get("last_war_score") or 0, proj["score"])
            else:
                final_status = proj["status"]
                final_4d = proj["score"]

            roster[tag]["status"] = final_status
            roster[tag]["last_war_score"] = final_4d
            roster[tag].pop("partial_score", None)
            roster[tag].pop("partial_decks", None)
            save_json(ROSTER_FILE, roster)
            if remove_from_kick_lists(
                war_state,
                tag,
                remove_mid_war=True,
                remove_50_50=(final_status == "Green"),
            ):
                save_json(WAR_STATE_FILE, war_state)

            status_badge_map = {
                "Green": ("🟢 Green (Safe)", 0x2ECC71),
                "Orange": ("🟠 Orange (Hold)", 0xE67E22),
                "Red": ("🔴 Red (Kick List)", 0xE74C3C),
            }
            status_label, embed_color = status_badge_map.get(final_status, ("⚪ Pending", 0x95A5A6))

            if proj["mode"] == "projected":
                norm_note = f" *(4-day equivalent: **{final_4d}** medals)*" if war_days == 3 else ""
                detail_line = (
                    f"**Deck-Adjusted Score:** {proj['actual_score']}→**{proj['graded_score']} medals** "
                    f"[{proj['responsible_decks']}/{proj['total_possible_decks']} responsible decks]{norm_note}"
                )
                title_txt = f"🛡️ Post-EOW Excuse Recalculated: {name}"
            elif proj["mode"] == "fallback_prior":
                detail_line = f"**Retained Score:** **{final_4d} medals**"
                title_txt = f"🛡️ Post-EOW Excuse Approved: {name}"
            else:
                detail_line = f"**0 Responsible Decks:** 1-week Safe pass (**{final_4d} medals**)"
                title_txt = f"🛡️ Post-EOW Excuse Approved: {name}"

            send_discord_embed(
                title=title_txt,
                description=(
                    f"**Player:** {name} {badge} (`{tag}`){proxy_note}\n"
                    f"**War Week:** {week_label} ({merged_ex_label})\n"
                    f"{detail_line}\n"
                    f"**Updated Roster Status:** {status_label}"
                ),
                color=embed_color,
                ping=False,
            )
            return

        return

    if is_future_week:
        sched = war_state.setdefault("scheduled_excuses", {}).setdefault(chosen_week_str, {})
        existing_days = set((sched.get(tag) or {}).get("days", []))
        merged_days = sorted(existing_days | set(days))
        sched[tag] = {
            "days": merged_days,
            "excused_at": now_ist_str,
        }
        save_json(WAR_STATE_FILE, war_state)
        merged_label = "All Battle Days (1–4)" if merged_days == [1, 2, 3, 4] else ", ".join(f"Day {d}" for d in merged_days)
        send_discord_embed(
            title=f"🛡️ Advance War Excuse Scheduled: {name}",
            description=(
                f"**Player:** {name} {badge} (`{tag}`){proxy_note}\n"
                f"**Scheduled War Week:** **{week_label}**\n"
                f"**Excused Days (Mid-War):** {merged_label}\n"
                f"*(Will activate automatically when that war week starts; EOW projects across remaining responsible decks.)*"
            ),
            color=0x2ECC71,
            ping=False,
        )
        return

    # Current active Battle Day or upcoming Training Day excuse for the ongoing war cycle
    excused = war_state.setdefault("excused_players", {})
    curr_sec = war_state.get("section_index")
    existing_days = set()
    if tag in excused and excused[tag].get("section_index") == curr_sec:
        existing_days = set(excused[tag].get("days", []))
    merged_days = sorted(existing_days | set(days))

    excused[tag] = {
        "days": merged_days,
        "section_index": curr_sec,
        "war_week": curr_thu_str,
        "excused_at": now_ist_str,
    }
    remove_from_kick_lists(war_state, tag, remove_mid_war=True)
    save_json(WAR_STATE_FILE, war_state)

    merged_label = "All Battle Days (1–4)" if merged_days == [1, 2, 3, 4] else ", ".join(f"Day {d}" for d in merged_days)
    send_discord_embed(
        title=f"🛡️ Missed War Excuse Approved: {name}",
        description=(
            f"**Player:** {name} {badge} (`{tag}`){proxy_note}\n"
            f"**War Week:** {week_label}\n"
            f"**Excused Days (Mid-War):** {merged_label}\n"
            f"**EOW Grading:** Protected from mid-war kicks on excused day(s); EOW projects across remaining responsible decks."
        ),
        color=0x2ECC71,
        ping=False,
    )


def did_finish_by_day3(race_resp, curr_period_idx):
    """Return True if our clan crossed 10,000 Movement Points on or before Battle Day 3."""
    if curr_period_idx is None:
        return False
    day3_period_idx = curr_period_idx - 1
    for plog in race_resp.get("periodLogs") or []:
        if plog.get("periodIndex") == day3_period_idx:
            for item in plog.get("items") or []:
                if (item.get("clan") or {}).get("tag") == CLAN_TAG:
                    end_points = item.get("progressEndOfDay")
                    if end_points is not None:
                        return end_points >= 10000
                    break
            break
    return race_resp.get("clan", {}).get("periodPoints", 0) == 0


# ==========================================
# MAIN EXECUTION LOOP
# ==========================================
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--manual-tag", type=str, help="Player tag for manual RoyaleAPI score")
    parser.add_argument("--manual-score", type=float, help="Last war medals for manual entry (rounded to int)")
    parser.add_argument("--social-tag", type=str, help="Player tag for social status update")
    parser.add_argument("--social-status", type=str, help="Social status: None, Discord, Instagram, Both")
    parser.add_argument("--vet-tag", type=str, help="Vet a Discord applicant before they join")
    parser.add_argument("--committed", action="store_true", help="Fast-track Spy + War Deck check only")
    parser.add_argument("--approve-tag", type=str, help="Pre-approve committed Discord/IG joiner at SAFE_THRESHOLD")
    parser.add_argument("--excuse-tag", type=str, help="Player tag for approved missed-war excuse")
    parser.add_argument("--excuse-days", type=str, default="1,2,3,4", help="Comma-separated Battle Days (1-4)")
    parser.add_argument("--excuse-week", type=str, default="", help="War Week Thursday start date YYYY-MM-DD")
    parser.add_argument("--social-source", type=str, default="discord", help="Submission source: discord or instagram")
    parser.add_argument("--report", action="store_true", help="Send a live mid-day war report")
    args = parser.parse_args()

    if args.vet_tag is not None:
        handle_vet_applicant(args.vet_tag, committed=args.committed)
        return

    if args.approve_tag is not None:
        handle_approve_joiner(args.approve_tag, social_source=args.social_source)
        return

    if args.excuse_tag is not None:
        handle_excuse_player(
            args.excuse_tag,
            args.excuse_days,
            args.excuse_week,
            social_source=args.social_source,
        )
        return

    if args.social_tag is not None and args.social_status is not None:
        handle_social_update(args.social_tag, args.social_status)
        return

    if args.manual_tag is not None and args.manual_score is not None:
        handle_manual_score(args.manual_tag, args.manual_score)
        return

    now_ist = datetime.now(IST)
    now_ist_str = now_ist.isoformat(timespec="seconds")
    roster = load_json(ROSTER_FILE, {})
    war_state = load_json(WAR_STATE_FILE, {})
    socials = load_json(SOCIALS_FILE, {})
    departed = load_json(DEPARTED_FILE, {})
    exit_history = load_json(EXIT_HISTORY_FILE, {})
    minis = load_minis(war_state)

    members_resp = api_get(f"/clans/{encode_tag(CLAN_TAG)}/members")
    race_resp = api_get(f"/clans/{encode_tag(CLAN_TAG)}/currentriverrace")
    if not members_resp or not race_resp:
        print("Failed to fetch clan data. Exiting.")
        return

    all_current_members = {m["tag"]: m for m in members_resp.get("items", [])}
    active_mini_members = {t: m for t, m in all_current_members.items() if t in minis}
    current_members = {t: m for t, m in all_current_members.items() if t not in minis}
    total_live_count = len(all_current_members)
    active_tags = set(current_members.keys())

    # Silently strip any newly-added mini tags from tracked state before Step 1 / Step 3
    cleanup_minis_from_state(minis, roster, departed, exit_history, war_state)
    first_run = len(roster) == 0

    for tag, m in current_members.items():
        if tag in roster:
            roster[tag]["name"] = m["name"]
            roster[tag]["role"] = m["role"]

    last_war_scores = {}
    if first_run:
        rlog = api_get(f"/clans/{encode_tag(CLAN_TAG)}/riverracelog?limit=1")
        if rlog and rlog.get("items"):
            for standing in rlog["items"][0].get("standings", []):
                if standing["clan"]["tag"] == CLAN_TAG:
                    for p in standing["clan"].get("participants", []):
                        last_war_scores[p["tag"]] = p.get("fame", 0)
                    break

    # Snapshot active kick suggestions BEFORE Step 1 transitions clear/replace them
    pre_transition_kicks = get_active_mid_war_kicks(war_state) | get_active_50_50_kicks(war_state)

    # 1. Check for War Day / War End Transition
    curr_period_idx = race_resp.get("periodIndex")
    curr_period_type = race_resp.get("periodType")
    curr_section_idx = race_resp.get("sectionIndex")
    clan_finish_time = parse_cr_time(race_resp.get("clan", {}).get("finishTime"))
    curr_war_day_num = (
        max(1, min(4, (curr_period_idx % 7) - 2))
        if (curr_period_type in WAR_PERIOD_TYPES and curr_period_idx is not None)
        else 0
    )
    prev_period_idx = war_state.get("period_index")
    prev_period_type = war_state.get("period_type")
    eow_attempted_this_run = False
    clan_rapi_url = f"https://royaleapi.com/clan/{CLAN_TAG.replace('#', '')}/war/analytics"

    if prev_period_idx is not None and curr_period_idx != prev_period_idx:
        if prev_period_type in WAR_PERIOD_TYPES:
            # Reconcile final 0-14 min attacks/fame before EOD or Day 3 early finish
            reconcile_pre_transition_stats(roster, race_resp, curr_period_type)

            war_day_num = max(1, min(4, (prev_period_idx % 7) - 2))
            prev_sec = war_state.get("section_index")
            early_finished_this_war = (
                war_state.get("early_eow_section") is not None
                and war_state.get("early_eow_section") == prev_sec
                and prev_period_type == "warDay"
            )
            if not early_finished_this_war:
                is_day3_early_finish_now = (
                    curr_period_type == "warDay"
                    and curr_war_day_num == 4
                    and clan_finish_time is not None
                    and did_finish_by_day3(race_resp, curr_period_idx)
                )
                is_finishing_day = (curr_period_type == "training") or is_day3_early_finish_now

                if not is_finishing_day:
                    if prev_period_type == "warDay":
                        for plog in race_resp.get("periodLogs") or []:
                            if plog.get("periodIndex") == prev_period_idx and plog.get("items"):
                                war_state["daily_standings"] = [
                                    {
                                        "tag": item["clan"]["tag"],
                                        "points": item.get("pointsEarned", 0),
                                    }
                                    for item in plog["items"]
                                    if item.get("clan", {}).get("tag")
                                ]
                                break

                    post_daily_eod_report(
                        war_day_num,
                        roster,
                        war_state,
                        socials,
                        active_tags=active_tags,
                    )

            for store in (roster, departed):
                for tag in store:
                    store[tag].setdefault("daily_decks", {})[str(war_day_num)] = store[tag].get("decks_today", 0)

            if curr_period_type == "training":
                war_state.pop("mid_war_suggested_kicks", None)
                war_state.pop("last_50_50_kicks", None)
                if not early_finished_this_war:
                    deck_snapshot = {
                        tag: {
                            "decks_used": info.get("decks_used", 0),
                            "training_decks": info.get("training_decks"),
                            "daily_decks": dict(info.get("daily_decks") or {}),
                        }
                        for tag, info in roster.items()
                    }
                    excused_days_map = {
                        t: (ex.get("days") or [1, 2, 3, 4])
                        for t, ex in (war_state.get("excused_players") or {}).items()
                        if ex.get("section_index") == prev_sec
                    }
                    excused_tags = list(excused_days_map.keys())
                    eow_attempted_this_run = True
                    eow_war_end, eow_pinged = post_end_of_war_verdict(
                        roster,
                        socials,
                        now_ist,
                        deck_snapshot,
                        excused_tags=excused_tags,
                        excused_days_map=excused_days_map,
                        active_tags=active_tags,
                    )
                    if eow_war_end:
                        war_state.pop("pending_eow", None)
                        clear_excuses_for_section(war_state, prev_sec)
                        purge_departed_before(departed, eow_war_end)
                    else:
                        war_state["pending_eow"] = {
                            "created_at": now_ist_str,
                            "deck_snapshot": deck_snapshot,
                            "excused_tags": excused_tags,
                            "excused_days_map": excused_days_map,
                            "section_index": prev_sec,
                            "delay_alerted": False,
                        }
                    send_clan_setting_reminder(
                        "Open",
                        "War Week has ended! Switch clan settings back to **Open** for Training Day recruiting.",
                        ping=(eow_war_end is None or not eow_pinged),
                    )
                for store in (roster, departed):
                    for tag in store:
                        store[tag]["decks_prev_days"] = 0
                        store[tag]["decks_used"] = 0
                        store[tag]["training_decks"] = 0
                        store[tag]["fame"] = 0
                        store[tag]["daily_decks"] = {}
            else:
                for store in (roster, departed):
                    for tag in store:
                        store[tag]["decks_prev_days"] = (
                            store[tag].get("decks_prev_days", 0)
                            + store[tag].get("decks_today", 0)
                        )
        elif curr_period_type in WAR_PERIOD_TYPES:
            war_state.pop("early_eow_section", None)
            war_state.pop("mid_war_suggested_kicks", None)
            war_state.pop("last_50_50_kicks", None)
            expired_pending = war_state.pop("pending_eow", None)
            if expired_pending:
                clear_excuses_for_section(war_state, expired_pending.get("section_index"))
                send_discord_embed(
                    title="⚠️ End-of-War Verdict Expired",
                    description=(
                        f"Supercell's war log was never available before Battle Day 1 began, so last week's automated EOW report was skipped.\n"
                        f"👉 **[Check Clan War Analytics on RoyaleAPI]({clan_rapi_url})**"
                    ),
                    color=0xE67E22,
                    url=clan_rapi_url,
                )
            war_state["war_week_start_ist"] = now_ist_str
            for store in (roster, departed):
                for tag in store:
                    store[tag]["decks_prev_days"] = 0
                    store[tag]["decks_used"] = 0
                    store[tag]["fame"] = 0
                    store[tag]["daily_decks"] = {}
            send_clan_setting_reminder(
                "Invite Only",
                "Battle Day 1 has started! Switch clan settings to **Invite Only** to block opponent minis and mid-day hoppers.",
            )

        for store in (roster, departed):
            for tag in store:
                store[tag]["login_count"] = 0
                store[tag]["last_login_counted_at"] = None
                store[tag]["decks_today"] = 0
        war_state["day_start_ist"] = now_ist_str

    # 1b. Retry deferred End-of-War verdict
    if not eow_attempted_this_run and war_state.get("pending_eow"):
        pending = war_state["pending_eow"]
        pending_dt = parse_cr_time(pending.get("created_at"))
        if curr_period_type != "training" or (pending_dt and (now_ist - pending_dt) > timedelta(hours=EOW_FRESHNESS_HOURS)):
            send_discord_embed(
                title="⚠️ End-of-War Verdict Expired (48h)",
                description=(
                    f"Supercell's `/riverracelog` remained unavailable or stale for over {EOW_FRESHNESS_HOURS} hours, so automated EOW grading was skipped.\n"
                    f"👉 **[Check Clan War Analytics on RoyaleAPI]({clan_rapi_url})**"
                ),
                color=0xE67E22,
                url=clan_rapi_url,
            )
            clear_excuses_for_section(war_state, pending.get("section_index"))
            war_state.pop("pending_eow", None)
            war_state.pop("mid_war_suggested_kicks", None)
            war_state.pop("last_50_50_kicks", None)
        else:
            eow_war_end, _ = post_end_of_war_verdict(
                roster,
                socials,
                now_ist,
                pending.get("deck_snapshot"),
                excused_tags=pending.get("excused_tags"),
                excused_days_map=pending.get("excused_days_map"),
                active_tags=active_tags,
            )
            if eow_war_end:
                clear_excuses_for_section(war_state, pending.get("section_index"))
                war_state.pop("pending_eow", None)
                war_state.pop("mid_war_suggested_kicks", None)
                war_state.pop("last_50_50_kicks", None)
                purge_departed_before(departed, eow_war_end)
            elif not pending.get("delay_alerted") and pending_dt and (now_ist - pending_dt) >= timedelta(hours=1):
                send_discord_embed(
                    title="⏳ End-of-War Verdict Delayed",
                    description=(
                        f"Waiting on Supercell's API to publish this week's `/riverracelog`. The bot will keep retrying automatically (up to {EOW_FRESHNESS_HOURS}h).\n"
                        f"👉 **[View Clan War Analytics on RoyaleAPI]({clan_rapi_url})**"
                    ),
                    color=0x95A5A6,
                    url=clan_rapi_url,
                    ping=False,
                )
                pending["delay_alerted"] = True

    war_state["period_index"] = curr_period_idx
    war_state["period_type"] = curr_period_type
    war_state["section_index"] = curr_section_idx
    if "day_start_ist" not in war_state:
        war_state["day_start_ist"] = now_ist_str

    # Promote scheduled future-week excuses matching the current war cycle
    activate_scheduled_excuses(war_state, now_ist)

    # 1c. Automatic Day 3 Early Finish
    if (
        curr_period_type == "warDay"
        and curr_war_day_num == 4
        and clan_finish_time is not None
        and did_finish_by_day3(race_resp, curr_period_idx)
        and curr_section_idx is not None
        and war_state.get("early_eow_section") != curr_section_idx
    ):
        deck_snapshot = {
            tag: {
                "decks_used": info.get("decks_used", 0),
                "training_decks": info.get("training_decks"),
                "daily_decks": dict(info.get("daily_decks") or {}),
            }
            for tag, info in roster.items()
        }
        excused_days_map = {
            t: (ex.get("days") or [1, 2, 3, 4])
            for t, ex in (war_state.get("excused_players") or {}).items()
            if ex.get("section_index") == curr_section_idx
        }
        excused_tags = list(excused_days_map.keys())
        early_war_end, early_pinged = post_early_end_of_war_verdict(
            roster,
            socials,
            race_resp,
            clan_finish_time,
            deck_snapshot,
            excused_tags=excused_tags,
            excused_days_map=excused_days_map,
            active_tags=active_tags,
        )
        war_state["early_eow_section"] = curr_section_idx
        war_state.pop("pending_eow", None)
        war_state.pop("mid_war_suggested_kicks", None)
        war_state.pop("last_50_50_kicks", None)
        clear_excuses_for_section(war_state, curr_section_idx)
        purge_departed_before(departed, early_war_end)
        send_clan_setting_reminder(
            "Open",
            "The clan crossed **10,000 Movement Points** on Battle Day 3! Switch clan settings back to **Open** for recruiting (Day 4 is now treated as Training Day 0).",
            ping=(not early_pinged),
        )

    refresh_opponent_spy_cache(race_resp, war_state)
    day_start = parse_cr_time(war_state.get("day_start_ist"))
    hours_since_day_start = ((now_ist - day_start).total_seconds() / 3600.0) if day_start else 24.0

    # 2. Map live war stats
    if curr_period_type in WAR_PERIOD_TYPES:
        war_state["daily_standings"] = [
            {
                "tag": c.get("tag"),
                "name": c.get("name", c.get("tag")),
                "points": c.get("fame", 0) if curr_period_type == "colosseum" else c.get("periodPoints", 0),
            }
            for c in race_resp.get("clans", [])
            if c.get("tag")
        ]
    decks_today_map = {}
    api_decks_used_map = {}
    fame_map = {}
    for p in race_resp.get("clan", {}).get("participants", []):
        api_decks_used_map[p["tag"]] = p.get("decksUsed", 0)
        if curr_period_type in WAR_PERIOD_TYPES:
            decks_today_map[p["tag"]] = p.get("decksUsedToday", 0)
            fame_map[p["tag"]] = p.get("fame", 0)

    # 2b. Track active minis silently; ping after 2h in clan and repeat every 6h until removed
    track_and_remind_minis(
        active_mini_members,
        minis,
        war_state,
        now_ist,
        total_live_count,
        curr_period_type,
        decks_today_map,
    )

    # 3. Archive players who left (7-day departed.json + 2-week read-only exit_history.json) + Exit alerts
    suppressed_kicks = (
        pre_transition_kicks
        | get_active_mid_war_kicks(war_state)
        | get_active_50_50_kicks(war_state)
    )
    departed_this_run = []
    for tag in list(roster.keys()):
        if tag not in current_members:
            archived = roster.pop(tag)
            exit_rec = build_exit_record(tag, archived, war_state, now_ist)
            exit_history[tag] = exit_rec
            archived["left_at"] = now_ist_str
            departed[tag] = archived
            departed_this_run.append(tag)

            archived_status = archived.get("status", "Pending")
            if archived_status == "Pending":
                send_pending_exit_alert(tag, archived, exit_rec, socials)
            elif archived_status != "Red" and tag not in suppressed_kicks:
                send_member_left_alert(tag, archived, exit_rec, socials)

    for tag in departed_this_run:
        remove_from_kick_lists(war_state, tag, remove_mid_war=True, remove_50_50=True)

    for tag in list(departed.keys()):
        left_dt = parse_cr_time(departed[tag].get("left_at"))
        if not left_dt or (now_ist - left_dt) > timedelta(days=7):
            del departed[tag]

    prune_exit_history(exit_history, war_state, now_ist)

    # 4. Detect New Joiners / Re-joiners & Update Roster / Login Counts
    war_start, war_end, target_season, target_section = (None, None, None, None)
    qualifying_joiners = []
    eow_pending = bool(war_state.get("pending_eow"))

    def queue_vetting_retry(tag, member):
        roster[tag]["needs_vetting"] = True
        if "vetting_queued_at" not in roster[tag]:
            roster[tag]["vetting_queued_at"] = now_ist_str
        if not roster[tag].get("vetting_delay_alerted"):
            queued_dt = parse_cr_time(roster[tag].get("vetting_queued_at"))
            if queued_dt and (now_ist - queued_dt) >= timedelta(hours=1):
                badge = get_social_badge(tag, socials)[0]
                rapi_url = f"https://royaleapi.com/player/{tag.replace('#', '')}"
                send_discord_embed(
                    title=f"⏳ Auto-Vetting Delayed: {member['name']}",
                    description=(
                        f"**Player:** {member['name']} {badge} (`{tag}`)\n"
                        f"Auto-vetting has been delayed over 1 hour due to Supercell API / pending EOW. The bot will keep retrying automatically.\n"
                        f"👉 **[Check RoyaleAPI CW2 History]({rapi_url})** or run `/score tag:{tag} medals:<score>` manually."
                    ),
                    color=0x95A5A6,
                    url=rapi_url,
                    ping=False,
                )
                roster[tag]["vetting_delay_alerted"] = True

    def apply_exit_override(tag, exit_rec):
        """Override roster status/score for unappealed Not-Green direct rejoiners."""
        if not exit_rec or not exit_rec.get("appeal_required") or exit_rec.get("appeal_approved"):
            return False
        ovr_status = exit_rec.get("override_status")
        ovr_score = exit_rec.get("override_score", 0)
        curr_status = roster[tag].get("status")
        curr_score = roster[tag].get("last_war_score")

        if ovr_status == "Red":
            roster[tag]["status"] = "Red"
            roster[tag]["last_war_score"] = min(curr_score, ovr_score) if curr_score is not None else ovr_score
            roster[tag].pop("partial_score", None)
            roster[tag].pop("partial_decks", None)
            return True
        if ovr_status == "Orange" and curr_status != "Red":
            roster[tag]["status"] = "Orange"
            roster[tag]["last_war_score"] = min(curr_score, ovr_score) if curr_score is not None else ovr_score
            roster[tag].pop("partial_score", None)
            roster[tag].pop("partial_decks", None)
            return True
        return False

    def try_vet_member(tag, member, exit_rec=None):
        nonlocal war_start, war_end, target_season, target_section
        if eow_pending:
            queue_vetting_retry(tag, member)
            return
        if war_start is None:
            war_start, war_end, target_season, target_section = get_last_completed_war_window()
        if war_start:
            status, score, retry_needed, partial_info = vet_new_joiner(
                member,
                war_start,
                war_end,
                target_season,
                target_section,
                war_state=war_state,
                exit_record=exit_rec,
            )
            if retry_needed:
                queue_vetting_retry(tag, member)
                return
            roster[tag]["status"] = status
            roster[tag]["last_war_score"] = score
            if partial_info:
                roster[tag]["partial_score"] = partial_info["score"]
                roster[tag]["partial_decks"] = partial_info["decks"]
            else:
                roster[tag].pop("partial_score", None)
                roster[tag].pop("partial_decks", None)
            roster[tag].pop("needs_vetting", None)
            roster[tag].pop("needs_safety_check", None)
            roster[tag].pop("vetting_queued_at", None)
            roster[tag].pop("vetting_delay_alerted", None)
            apply_exit_override(tag, exit_rec)
            final_status = roster[tag]["status"]
            if final_status in ("Orange", "Green"):
                qualifying_joiners.append(member["name"])
        else:
            queue_vetting_retry(tag, member)

    def try_safety_check_member(tag, member, context_label="Rejoined Player"):
        """Run spy + today's war deck check for joiners/rejoiners who skip full medal vetting (silent if clean)."""
        safety = run_joiner_safety_check(tag, war_state)
        if safety["api_failed"]:
            roster[tag]["needs_safety_check"] = True
            return
        roster[tag].pop("needs_safety_check", None)
        if not safety["warning_lines"]:
            return

        badge = get_social_badge(tag, socials)[0]
        role_str = format_role(member.get("role", "member"))
        skipped_note = (
            f"\nℹ️ **Battlelog Notice:** Skipped **{safety['skipped_battles']}** empty/malformed battle "
            f"{'entry' if safety['skipped_battles'] == 1 else 'entries'} returned by Supercell."
            if safety["skipped_battles"] > 0
            else ""
        )
        if safety["spy_alerts"]:
            title = f"🚨 SPY ALERT — {context_label}: {member['name']}"
            color = 0xE74C3C
        else:
            title = f"⚠️ War Deck Alert — {context_label}: {member['name']}"
            color = 0xE67E22

        send_discord_embed(
            title=title,
            description=(
                f"**Player:** {member['name']} ({role_str}) {badge} (`{tag}`)\n\n"
                + "\n".join(safety["warning_lines"])
                + skipped_note
            ),
            color=color,
            ping=True,
        )

    preapproved_joiners = war_state.setdefault("preapproved_joiners", {})
    for p_tag in list(preapproved_joiners.keys()):
        exp_dt = parse_cr_time(preapproved_joiners[p_tag].get("expires_at"))
        if not exp_dt or now_ist > exp_dt:
            del preapproved_joiners[p_tag]

    for tag, m in current_members.items():
        curr_last_seen_ist = to_ist_iso(m.get("lastSeen"))
        today_decks = decks_today_map.get(tag, 0)
        api_decks_used = api_decks_used_map.get(tag, 0)

        if tag not in roster:
            preapproved_entry = preapproved_joiners.pop(tag, None)
            is_preapproved = preapproved_entry is not None
            pa_status = (preapproved_entry or {}).get("status", "Green")
            pa_score = (preapproved_entry or {}).get("score")
            if pa_score is None:
                pa_score = SAFE_THRESHOLD
            pa_preserve_higher = bool((preapproved_entry or {}).get("preserve_higher", True))
            exit_rec = exit_history.get(tag)
            if is_preapproved and exit_rec:
                exit_rec["appeal_approved"] = True
                exit_rec["appeal_approved_at"] = now_ist_str

            if tag in departed:
                restored = departed.pop(tag)
                prev_left_at = restored.pop("left_at", None)
                restored["name"] = m["name"]
                restored["role"] = m["role"]
                if curr_last_seen_ist:
                    restored["last_seen"] = curr_last_seen_ist
                prev_decks = restored.get("decks_prev_days", 0) if curr_period_type in WAR_PERIOD_TYPES else 0
                restored["decks_prev_days"] = prev_decks
                if curr_period_type == "training":
                    restored["training_decks"] = max(restored.get("training_decks") or 0, api_decks_used)
                    restored["decks_used"] = 0
                    restored["decks_today"] = 0
                    restored["fame"] = 0
                elif curr_period_type in WAR_PERIOD_TYPES:
                    restored["decks_today"] = max(restored.get("decks_today", 0), today_decks)
                    effective_today = restored["decks_today"]
                    if (
                        curr_war_day_num == 1
                        and api_decks_used >= effective_today
                        and (
                            restored.get("training_decks") is None
                            or (hours_since_day_start < 1.0 and api_decks_used > effective_today)
                        )
                    ):
                        restored["training_decks"] = max(
                            restored.get("training_decks") or 0,
                            api_decks_used - effective_today,
                        )
                    t_decks = restored.get("training_decks")
                    if t_decks is not None:
                        computed_decks_used = max(0, api_decks_used - t_decks)
                    else:
                        computed_decks_used = prev_decks + restored["decks_today"]
                    restored["decks_used"] = max(restored.get("decks_used", 0), computed_decks_used)
                    restored["fame"] = max(restored.get("fame", 0), fame_map.get(tag, 0))
                else:
                    restored["decks_today"] = today_decks
                    restored["decks_used"] = prev_decks + today_decks
                    restored["fame"] = fame_map.get(tag, 0)

                if is_preapproved:
                    restored["status"] = pa_status
                    if pa_preserve_higher:
                        restored["last_war_score"] = max(restored.get("last_war_score") or 0, pa_score)
                    else:
                        restored["last_war_score"] = pa_score
                    restored.pop("needs_vetting", None)
                    restored.pop("vetting_queued_at", None)
                    restored.pop("vetting_delay_alerted", None)
                    restored.pop("partial_score", None)
                    restored.pop("partial_decks", None)

                roster[tag] = restored

                unappealed_exit = bool(exit_rec and exit_rec.get("appeal_required") and not exit_rec.get("appeal_approved"))
                if unappealed_exit:
                    apply_exit_override(tag, exit_rec)
                restored_status = roster[tag].get("status")

                if restored_status == "Red" or unappealed_exit:
                    badge, in_social = get_social_badge(tag, socials)
                    social_note = get_social_vetting_note(in_social)
                    left_dt = parse_cr_time(prev_left_at)
                    left_str = fmt_ist_date(left_dt) if left_dt else "Recently"
                    prev_score = roster[tag].get("last_war_score")
                    score_str = f"**{prev_score} medals**" if prev_score is not None else "Unknown"
                    exit_banner = (format_exit_history_banner(exit_rec, mode="direct_rejoin") + "\n\n") if exit_rec else ""
                    title_txt = (
                        f"🚨 Former Member Rejoined (No Appeal): {m['name']}"
                        if unappealed_exit
                        else f"🚨 Red / Kicked Player Rejoined: {m['name']}"
                    )
                    send_discord_embed(
                        title=title_txt,
                        description=(
                            f"{exit_banner}"
                            f"**Player:** {m['name']} ({format_role(m['role'])}) {badge} (`{tag}`)\n"
                            f"**Assigned Roster Status:** `{restored_status}` ({score_str})\n"
                            f"**Left Clan:** {left_str}"
                            f"{social_note}"
                        ),
                        color=0xE74C3C,
                    )
                if roster[tag].get("needs_vetting"):
                    try_vet_member(tag, m, exit_rec=exit_rec)
                else:
                    try_safety_check_member(
                        tag,
                        m,
                        context_label="Pre-Approved Rejoiner" if is_preapproved else "Returning Member",
                    )
                    if restored_status == "Pending":
                        badge, in_social = get_social_badge(tag, socials)
                        social_note = get_social_vetting_note(in_social)
                        rapi_url = f"https://royaleapi.com/player/{tag.replace('#', '')}"
                        p_score = roster[tag].get("partial_score")
                        p_decks = roster[tag].get("partial_decks", 0)
                        if p_score is not None:
                            pending_detail = (
                                f"**Captured Last War (Partial):** **{p_score} medals** ({p_decks} decks incl. training)\n"
                                f"👉 **[Check RoyaleAPI CW2 History]({rapi_url})** — add any unlisted last-week clan to **{p_score}** "
                                f"(or use **{p_score}** directly if RoyaleAPI is stale/missing last week) & run `/score tag:{tag} medals:<score>`."
                            )
                        else:
                            pending_detail = (
                                f"👉 **[Check RoyaleAPI CW2 History]({rapi_url})** for **exact last week war medals** "
                                f"(or **latest moving avg** if not in a clan that week) & run `/score tag:{tag} medals:<score>`."
                            )
                        send_discord_embed(
                            title=f"🔎 Pending Player Rejoined: {m['name']}",
                            description=(
                                f"**Player:** {m['name']} ({format_role(m['role'])}) {badge} (`{tag}`)\n"
                                f"{pending_detail}"
                                f"{social_note}"
                            ),
                            color=0x95A5A6,
                            url=rapi_url,
                        )
                    elif restored_status in ("Orange", "Green"):
                        qualifying_joiners.append(m["name"])
            else:
                init_score = last_war_scores.get(tag) if first_run else (pa_score if is_preapproved else None)
                if first_run:
                    if m["role"] == "leader" or init_score is None:
                        init_status = "Green"
                    else:
                        init_status = classify_score(init_score)[0]
                elif is_preapproved:
                    init_status = pa_status
                else:
                    init_status = "Pending"

                init_training_decks = None
                if curr_period_type == "training":
                    init_training_decks = api_decks_used
                    init_decks_used = 0
                elif curr_period_type in WAR_PERIOD_TYPES:
                    if curr_war_day_num == 1:
                        init_training_decks = max(0, api_decks_used - today_decks)
                    elif not first_run:
                        init_training_decks = 0
                    init_decks_used = (
                        max(0, api_decks_used - init_training_decks)
                        if init_training_decks is not None
                        else today_decks
                    )
                else:
                    init_decks_used = today_decks

                roster[tag] = {
                    "name": m["name"],
                    "role": m["role"],
                    "joined_at": now_ist_str,
                    "last_seen": curr_last_seen_ist,
                    "login_count": 0,
                    "last_login_counted_at": None,
                    "decks_prev_days": 0,
                    "decks_today": today_decks,
                    "decks_used": init_decks_used,
                    "training_decks": init_training_decks,
                    "daily_decks": {},
                    "fame": fame_map.get(tag, 0),
                    "status": init_status,
                    "last_war_score": init_score,
                    "last_war_actual_score": init_score if first_run else None,
                    "last_war_days": 4,
                }
                if not first_run:
                    if is_preapproved:
                        try_safety_check_member(tag, m, context_label="Pre-Approved Joiner")
                        qualifying_joiners.append(m["name"])
                    else:
                        try_vet_member(tag, m, exit_rec=exit_rec)
        else:
            curr_dt = parse_cr_time(curr_last_seen_ist)
            prev_dt = parse_cr_time(roster[tag].get("last_seen"))
            if curr_dt and (prev_dt is None or curr_dt > prev_dt):
                if not day_start or curr_dt >= day_start:
                    is_first_login_today = roster[tag].get("login_count", 0) == 0
                    counted_dt = parse_cr_time(roster[tag].get("last_login_counted_at")) or prev_dt
                    cooldown_elapsed = counted_dt is None or (curr_dt - counted_dt) >= timedelta(minutes=LOGIN_COOLDOWN_MINUTES)
                    if is_first_login_today or cooldown_elapsed:
                        roster[tag]["login_count"] = roster[tag].get("login_count", 0) + 1
                        roster[tag]["last_login_counted_at"] = curr_last_seen_ist
                    elif not roster[tag].get("last_login_counted_at") and roster[tag].get("last_seen"):
                        roster[tag]["last_login_counted_at"] = roster[tag]["last_seen"]
                roster[tag]["last_seen"] = curr_last_seen_ist
            prev_decks = roster[tag].get("decks_prev_days", 0) if curr_period_type in WAR_PERIOD_TYPES else 0
            roster[tag]["decks_prev_days"] = prev_decks
            if curr_period_type == "training":
                roster[tag]["training_decks"] = max(roster[tag].get("training_decks") or 0, api_decks_used)
                roster[tag]["decks_used"] = 0
                roster[tag]["decks_today"] = 0
                roster[tag]["fame"] = 0
            elif curr_period_type in WAR_PERIOD_TYPES:
                roster[tag]["decks_today"] = max(roster[tag].get("decks_today", 0), today_decks)
                effective_today = roster[tag]["decks_today"]
                if (
                    curr_war_day_num == 1
                    and api_decks_used >= effective_today
                    and (
                        roster[tag].get("training_decks") is None
                        or (hours_since_day_start < 1.0 and api_decks_used > effective_today)
                    )
                ):
                    roster[tag]["training_decks"] = max(
                        roster[tag].get("training_decks") or 0,
                        api_decks_used - effective_today,
                    )
                t_decks = roster[tag].get("training_decks")
                if t_decks is not None:
                    computed_decks_used = max(0, api_decks_used - t_decks)
                else:
                    computed_decks_used = prev_decks + roster[tag]["decks_today"]
                roster[tag]["decks_used"] = max(roster[tag].get("decks_used", 0), computed_decks_used)
                roster[tag]["fame"] = max(roster[tag].get("fame", 0), fame_map.get(tag, 0))
            else:
                roster[tag]["decks_today"] = today_decks
                roster[tag]["decks_used"] = prev_decks + today_decks
                roster[tag]["fame"] = fame_map.get(tag, 0)

            if roster[tag].get("needs_vetting"):
                try_vet_member(tag, m, exit_rec=exit_history.get(tag))
            elif roster[tag].get("needs_safety_check"):
                try_safety_check_member(tag, m, context_label="Returning / Pre-Approved Member")

    # 5. Trigger 50/50 Hold-List Kick Suggestion if any qualifying joiner brought clan to 50/50
    active_minis_for_50 = build_active_minis_list(
        list(all_current_members.values()),
        minis,
        war_state,
    )
    if qualifying_joiners and total_live_count >= 50:
        post_hold_kick_suggestion(
            roster,
            war_state,
            socials,
            ", ".join(qualifying_joiners),
            live_member_count=total_live_count,
            active_minis=active_minis_for_50,
        )
    elif total_live_count < 50:
        war_state.pop("last_50_50_kicks", None)

    # 6. On-demand live mid-day war report (/report)
    if args.report:
        if curr_period_type in WAR_PERIOD_TYPES:
            if is_early_war_finished(war_state):
                send_discord_embed(
                    title="🏁 War Already Finished (Day 3 Early Finish)",
                    description="The clan crossed **10,000 Movement Points** on Battle Day 3 and EOW grading has already been completed. Day 4 is treated as a rest/training day.",
                    color=0x2ECC71,
                    ping=False,
                )
            else:
                post_daily_eod_report(curr_war_day_num, roster, war_state, socials, is_live=True)
        else:
            send_discord_embed(
                title="ℹ️ Live War Report Unavailable",
                description="The clan is currently in **Training Days**. Live war reports are only available during Battle Days.",
                color=0x95A5A6,
                ping=False,
            )

    save_json(ROSTER_FILE, roster)
    save_json(WAR_STATE_FILE, war_state)
    save_json(DEPARTED_FILE, departed)
    save_json(EXIT_HISTORY_FILE, exit_history)
    print(f"Run complete at {now_ist_str}. Tracked {len(roster)} members ({len(active_mini_members)} active minis ignored).")


if __name__ == "__main__":
    main()
