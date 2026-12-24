const APPEALS_CHANNEL = "#missed-war-appeals";
const MAX_WAR_MEDALS = 3600;
const IST_OFFSET_MS = 5.5 * 3600 * 1000;
const EXIT_HISTORY_MAX_MS = 14 * 24 * 3600 * 1000;
const MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const BATTLE_DAY_RANGES = {
  1: { startDay: "Thu", endDay: "Fri", offset: 0 },
  2: { startDay: "Fri", endDay: "Sat", offset: 1 },
  3: { startDay: "Sat", endDay: "Sun", offset: 2 },
  4: { startDay: "Sun", endDay: "Mon", offset: 3 },
};

export default {
  async fetch(request, env, ctx) {
    if (request.method !== "POST") {
      return new Response("Method Not Allowed", { status: 405 });
    }

    const signature = request.headers.get("X-Signature-Ed25519");
    const timestamp = request.headers.get("X-Signature-Timestamp");
    const body = await request.text();

    if (!signature || !timestamp || !(await verifyDiscordSignature(body, signature, timestamp, env.DISCORD_PUBLIC_KEY))) {
      return new Response("Invalid request signature", { status: 401 });
    }

    const interaction = JSON.parse(body);
    const runInBackground = promise => {
      if (ctx && typeof ctx.waitUntil === "function") {
        ctx.waitUntil(promise);
      }
    };

    // 1. Discord Endpoint Ping
    if (interaction.type === 1) {
      return jsonResponse({ type: 1 });
    }

    // 2. Slash Commands
    if (interaction.type === 2) {
      const cmd = interaction.data.name;
      const options = Object.fromEntries((interaction.data.options || []).map(o => [o.name, o.value]));

      if (!isAdminMember(interaction, env)) {
        return jsonResponse({
          type: 4,
          data: { content: "⛔ Only Co-Leaders / Admins can run this command.", flags: 64 },
        });
      }

      if (cmd === "score") {
        const tag = normalizeCRTag(options.tag);
        if (!tag) {
          return jsonResponse({ type: 4, data: { content: `❌ Invalid player tag: \`${options.tag}\``, flags: 64 } });
        }
        const rawMedals = Number(options.medals);
        if (!Number.isFinite(rawMedals) || rawMedals < 0 || rawMedals > MAX_WAR_MEDALS) {
          return jsonResponse({
            type: 4,
            data: {
              flags: 64,
              content: `❌ Invalid medal score \`${options.medals}\`. Enter a realistic 4-day CW2 score between **0** and **${MAX_WAR_MEDALS}**.`,
            },
          });
        }

        runInBackground((async () => {
          const gh = await dispatchWorkflow(env, "manual_score.yml", {
            player_tag: tag,
            medals: String(rawMedals),
          });
          await editOriginalInteraction(interaction, {
            content: gh.ok
              ? `✅ Queued manual score **${rawMedals}** for \`${tag}\`.`
              : `❌ GitHub Error (${gh.status}): ${gh.error}`,
          });
        })());

        return jsonResponse({ type: 5, data: { flags: 64 } });
      }

      if (cmd === "social") {
        const tag = normalizeCRTag(options.tag);
        if (!tag) {
          return jsonResponse({ type: 4, data: { content: `❌ Invalid player tag: \`${options.tag}\``, flags: 64 } });
        }
        const statusStr = String(options.status);

        runInBackground((async () => {
          const gh = await dispatchWorkflow(env, "update_social.yml", {
            player_tag: tag,
            status: statusStr,
          });
          await editOriginalInteraction(interaction, {
            content: gh.ok
              ? `✅ Queued social status **${statusStr}** for \`${tag}\`.`
              : `❌ GitHub Error (${gh.status}): ${gh.error}`,
          });
        })());

        return jsonResponse({ type: 5, data: { flags: 64 } });
      }

      if (cmd === "vet") {
        const tag = normalizeCRTag(options.tag);
        if (!tag) {
          return jsonResponse({ type: 4, data: { content: `❌ Invalid player tag: \`${options.tag}\``, flags: 64 } });
        }

        runInBackground((async () => {
          const gh = await dispatchWorkflow(env, "vet_applicant.yml", {
            player_tag: tag,
            committed: "false",
          });
          await editOriginalInteraction(interaction, {
            content: gh.ok
              ? `🔎 Queued full vetting for \`${tag}\`. Results will post in the admin channel.`
              : `❌ GitHub Error (${gh.status}): ${gh.error}`,
          });
        })());

        return jsonResponse({ type: 5, data: { flags: 64 } });
      }

      if (cmd === "report") {
        runInBackground((async () => {
          const gh = await dispatchWorkflow(env, "cw2_bot.yml", { force_report: "true" });
          await editOriginalInteraction(interaction, {
            content: gh.ok
              ? "📊 Queued live mid-day war report."
              : `❌ GitHub Error (${gh.status}): ${gh.error}`,
          });
        })());

        return jsonResponse({ type: 5, data: { flags: 64 } });
      }

      if (cmd === "setup-missed-war") {
        return jsonResponse({
          type: 4,
          data: {
            allowed_mentions: { parse: [] },
            embeds: [
              {
                title: "📝 Missed War Excuses & Kick Appeals",
                color: 0xE67E22,
                description:
                  "Use this channel for **both** war excuses and war-kick appeals (for yourself or on behalf of an **Instagram** clan member):\n\n" +
                  "• **🛡️ Still in Clan (Avoid Kick):** Going to miss upcoming Battle Days, or already missed attacks in the current / previous war.\n" +
                  "• **🔄 Kicked for Missing War (Mid-War or After Day 4):** Want to rejoin after a war kick? Submit your appeal here instead of `#join-requests`. Once a Co-Leader approves your card, the bot recalculates your deck-adjusted score and grants a 72h rejoin pass if eligible (still-Red scores are blocked until `#join-requests` eligibility).\n\n" +
                  "**Before you submit:**\n" +
                  "• You must confirm the player will complete the clan's **minimum required war medals** next war week.\n" +
                  "• Select the exact **War Week** and **Battle Day(s)** (each Battle Day runs ~3:30 PM to ~3:30 PM IST across two dates), and explain the reason.\n" +
                  "• Co-Leaders will tap **✅ Approve & Protect** or **❌ Reject** on the card.",
              },
            ],
            components: [
              {
                type: 1,
                components: [
                  {
                    type: 2,
                    style: 1,
                    custom_id: "missed_war_open",
                    label: "Submit Excuse / Kick Appeal",
                    emoji: { name: "📝" },
                  },
                ],
              },
            ],
          },
        });
      }

      if (cmd === "setup-join-requests") {
        return jsonResponse({
          type: 4,
          data: {
            allowed_mentions: { parse: [] },
            embeds: [
              {
                title: "⚔️ Clan Join & Rejoin Requests",
                color: 0x3498DB,
                description:
                  `⚠️ **Kicked for missing war (during Battle Days or after Day 4)?**\n` +
                  `Do **not** apply here — submit an appeal in **${APPEALS_CHANNEL}** instead.\n\n` +
                  "**🙋 Join / Rejoin (Discord or IG Proxy):** Joining as a new member, rejoining peacefully, or submitting on behalf of an **Instagram** member? Confirm the minimum war medal requirement and submit the Player Tag for fast-track approval.\n\n" +
                  "**🛡️ Forward In-Game Request:** Elders / Co-Leaders can forward an in-game join request tag here for automatic full vetting.",
              },
            ],
            components: [
              {
                type: 1,
                components: [
                  {
                    type: 2,
                    style: 3,
                    custom_id: "join_req_self",
                    label: "Join / Rejoin Myself",
                    emoji: { name: "🙋" },
                  },
                  {
                    type: 2,
                    style: 1,
                    custom_id: "join_req_forward",
                    label: "Forward In-Game Request",
                    emoji: { name: "🛡️" },
                  },
                ],
              },
            ],
          },
        });
      }

      return jsonResponse({ type: 4, data: { content: "Unknown command.", flags: 64 } });
    }

    // 3. Message Components (Buttons & Select Menus)
    if (interaction.type === 3) {
      const customId = interaction.data.custom_id;

      // --- MISSED WAR / APPEALS PANEL FLOW ---
      if (customId === "missed_war_open") {
        return jsonResponse({
          type: 4,
          data: {
            flags: 64,
            content: "**Who is this missed-war excuse or kick appeal for?**",
            components: [
              {
                type: 1,
                components: [
                  {
                    type: 2,
                    style: 3,
                    custom_id: "missed_war_src:discord",
                    label: "Myself (Discord)",
                    emoji: { name: "🙋" },
                  },
                  {
                    type: 2,
                    style: 1,
                    custom_id: "missed_war_src:instagram",
                    label: "Instagram Member (Proxy)",
                    emoji: { name: "📸" },
                  },
                ],
              },
            ],
          },
        });
      }

      if (customId.startsWith("missed_war_src:")) {
        const source = normalizeSocialSource(customId.split(":")[1]);
        const promptText =
          source === "instagram"
            ? "**Has the Instagram member confirmed they will complete the clan's minimum required war medals next war week?**"
            : "**Do you confirm you will complete the clan's minimum required war medals next war week?**";
        const yesLabel = source === "instagram" ? "Yes, they confirmed" : "Yes, I commit";

        return jsonResponse({
          type: 7,
          data: {
            content: promptText,
            components: [
              {
                type: 1,
                components: [
                  { type: 2, style: 3, custom_id: `missed_war_commit_yes:${source}`, label: yesLabel },
                  { type: 2, style: 4, custom_id: "missed_war_commit_no", label: "No" },
                ],
              },
            ],
          },
        });
      }

      if (customId === "missed_war_commit_no") {
        return jsonResponse({
          type: 7,
          data: {
            content: "❌ Excuse protection / kick appeals require committing to next week's minimum war medals. Submission cancelled.",
            components: [],
          },
        });
      }

      if (customId === "missed_war_commit_yes" || customId.startsWith("missed_war_commit_yes:")) {
        const source = normalizeSocialSource(customId.split(":")[1]);
        const weekOptions = getWarWeekOptions();
        const proxyTag = source === "instagram" ? " *(Instagram Proxy)*" : "";
        return jsonResponse({
          type: 7,
          data: {
            content: `**Step 1 of 2${proxyTag} — Select the War Week (Thu–Mon) for this excuse or kick appeal:**`,
            components: [
              {
                type: 1,
                components: [
                  {
                    type: 3,
                    custom_id: `missed_war_week_select:${source}`,
                    placeholder: "Choose the War Week...",
                    min_values: 1,
                    max_values: 1,
                    options: weekOptions,
                  },
                ],
              },
            ],
          },
        });
      }

      if (customId === "missed_war_week_select" || customId.startsWith("missed_war_week_select:")) {
        const source = normalizeSocialSource(customId.split(":")[1]);
        const selectedWeek = (interaction.data?.values || [])[0] || "";
        const weekLabel = formatWarWeekLabel(selectedWeek);
        const dayOptions = getBattleDayOptions(selectedWeek);
        const proxyTag = source === "instagram" ? " *(Instagram Proxy)*" : "";
        return jsonResponse({
          type: 7,
          data: {
            content:
              `**Step 2 of 2${proxyTag} — War Week:** \`${weekLabel}\`\n` +
              `**Select the Battle Day(s) missed or to be missed:** *(each Battle Day runs ~3:30 PM to ~3:30 PM IST across two dates — pick Full War for post-Day-4 kicks, or select multiple days)*`,
            components: [
              {
                type: 1,
                components: [
                  {
                    type: 3,
                    custom_id: `missed_war_days_select:${selectedWeek}:${source}`,
                    placeholder: "Choose Battle Day(s)...",
                    min_values: 1,
                    max_values: 5,
                    options: dayOptions,
                  },
                ],
              },
            ],
          },
        });
      }

      if (customId === "missed_war_days_select" || customId.startsWith("missed_war_days_select:")) {
        const parts = customId.split(":");
        const selectedWeek = parts[1] || "";
        const source = normalizeSocialSource(parts[2]);
        const selectedDays = normalizeDaysCsv(interaction.data?.values || []);
        const isIg = source === "instagram";

        return jsonResponse({
          type: 9,
          data: {
            custom_id: `missed_war_modal:${selectedWeek}:${selectedDays}:${source}`,
            title: isIg ? "IG Proxy: Missed War / Appeal" : "Missed War Excuse / Appeal",
            components: [
              {
                type: 1,
                components: [
                  {
                    type: 4,
                    custom_id: "player_tag",
                    label: isIg ? "Instagram Member's Player Tag Only" : "Player Tag Only (No Name)",
                    style: 1,
                    placeholder: "e.g. #2PP0G89",
                    required: true,
                    max_length: 16,
                  },
                ],
              },
              {
                type: 1,
                components: [
                  {
                    type: 4,
                    custom_id: "reason",
                    label: "Reason for Missing",
                    style: 2,
                    placeholder: isIg
                      ? "Briefly explain the IG member's reason for missing war attacks..."
                      : "Briefly explain why you missed or will miss war attacks...",
                    required: true,
                    max_length: 400,
                  },
                ],
              },
            ],
          },
        });
      }

      // --- JOIN REQUESTS PANEL FLOW ---
      if (customId === "join_req_self") {
        return jsonResponse({
          type: 4,
          data: {
            flags: 64,
            content:
              `**Who is this join / rejoin request for?**\n` +
              `*(If the player was kicked for missing war, cancel here and appeal in **${APPEALS_CHANNEL}** instead.)*`,
            components: [
              {
                type: 1,
                components: [
                  {
                    type: 2,
                    style: 3,
                    custom_id: "join_self_src:discord",
                    label: "Myself (Discord)",
                    emoji: { name: "🙋" },
                  },
                  {
                    type: 2,
                    style: 1,
                    custom_id: "join_self_src:instagram",
                    label: "Instagram Member (Proxy)",
                    emoji: { name: "📸" },
                  },
                ],
              },
            ],
          },
        });
      }

      if (customId.startsWith("join_self_src:")) {
        const source = normalizeSocialSource(customId.split(":")[1]);
        const isIg = source === "instagram";
        const promptText = isIg
          ? `**Has the Instagram member committed to completing the clan's minimum required war medals every war week?**\n*(If they were kicked for missing war, cancel here and submit their appeal in **${APPEALS_CHANNEL}** instead.)*`
          : `**Do you commit to completing the clan's minimum required war medals every war week?**\n*(If you were kicked for missing war, cancel here and appeal in **${APPEALS_CHANNEL}** instead.)*`;

        return jsonResponse({
          type: 7,
          data: {
            content: promptText,
            components: [
              {
                type: 1,
                components: [
                  {
                    type: 2,
                    style: 3,
                    custom_id: `join_self_commit_yes:${source}`,
                    label: isIg ? "Yes, they commit" : "Yes, I commit",
                  },
                  { type: 2, style: 4, custom_id: "join_self_commit_no", label: "No" },
                ],
              },
            ],
          },
        });
      }

      if (customId === "join_self_commit_no") {
        return jsonResponse({
          type: 7,
          data: {
            content: "❌ Completing the clan's minimum war medals is required to join. Request cancelled.",
            components: [],
          },
        });
      }

      if (customId === "join_self_commit_yes" || customId.startsWith("join_self_commit_yes:")) {
        const source = normalizeSocialSource(customId.split(":")[1]);
        const isIg = source === "instagram";
        return jsonResponse({
          type: 9,
          data: {
            custom_id: `join_self_modal:${source}`,
            title: isIg ? "IG Proxy: Join / Rejoin Request" : "Join / Rejoin Request",
            components: [
              {
                type: 1,
                components: [
                  {
                    type: 4,
                    custom_id: "player_tag",
                    label: isIg ? "Instagram Member's Player Tag Only" : "Player Tag Only (No Name)",
                    style: 1,
                    placeholder: "e.g. #2PP0G89",
                    required: true,
                    max_length: 16,
                  },
                ],
              },
            ],
          },
        });
      }

      if (customId === "join_req_forward") {
        return jsonResponse({
          type: 9,
          data: {
            custom_id: "join_forward_modal",
            title: "Forward In-Game Join Request",
            components: [
              {
                type: 1,
                components: [
                  {
                    type: 4,
                    custom_id: "player_tag",
                    label: "Applicant Player Tag Only (No Name)",
                    style: 1,
                    placeholder: "e.g. #2PP0G89",
                    required: true,
                    max_length: 16,
                  },
                ],
              },
            ],
          },
        });
      }

      // --- ADMIN VERDICT BUTTONS ON JOIN REQUEST CARDS ---
      if (
        customId.startsWith("join_self_approve:") ||
        customId.startsWith("join_self_reject:") ||
        customId.startsWith("join_fwd_accept:") ||
        customId.startsWith("join_fwd_reject:")
      ) {
        if (!isAdminMember(interaction, env)) {
          return jsonResponse({
            type: 4,
            data: { content: "⛔ Only Co-Leaders / Admins can action join requests.", flags: 64 },
          });
        }

        const adminId = interaction.member?.user?.id || interaction.user?.id;
        const [action, rawTag, rawSource] = customId.split(":");
        const source = normalizeSocialSource(rawSource);
        const existingEmbed = interaction.message?.embeds?.[0] || { description: "" };

        if (isCardAlreadyActioned(existingEmbed)) {
          return jsonResponse({
            type: 4,
            data: { content: "ℹ️ This join request has already been actioned.", flags: 64 },
          });
        }

        if (action === "join_self_approve") {
          const ageErr = checkCardAge(interaction.message?.timestamp, 72);
          if (ageErr) {
            return jsonResponse({ type: 4, data: { content: ageErr, flags: 64 } });
          }

          runInBackground((async () => {
            const gh = await dispatchWorkflow(env, "approve_joiner.yml", {
              player_tag: rawTag,
              social_source: source,
            });
            if (!gh.ok) {
              await sendFollowupMessage(interaction, {
                flags: 64,
                content: `❌ GitHub Error (${gh.status}): ${gh.error}`,
              });
              return;
            }
            const socialLabel = source === "instagram" ? "Instagram" : "Discord";
            await editOriginalInteraction(interaction, {
              embeds: [
                {
                  ...existingEmbed,
                  color: 0x2ECC71,
                  description: `${existingEmbed.description}\n\n✅ **Approved & Set Safe** by <@${adminId}>`,
                  footer: { text: `Pre-approved in bot (Green / SAFE_THRESHOLD + ${socialLabel} social synced).` },
                },
              ],
              components: [],
            });
          })());

          return jsonResponse({ type: 6 });
        }

        if (action === "join_self_reject" || action === "join_fwd_reject") {
          return jsonResponse({
            type: 7,
            data: {
              embeds: [
                {
                  ...existingEmbed,
                  color: 0xE74C3C,
                  description: `${existingEmbed.description}\n\n❌ **Rejected** by <@${adminId}>`,
                  footer: { text: "Rejected." },
                },
              ],
              components: [],
            },
          });
        }

        // join_fwd_accept (visual-only)
        return jsonResponse({
          type: 7,
          data: {
            embeds: [
              {
                ...existingEmbed,
                color: 0x2ECC71,
                description: `${existingEmbed.description}\n\n✅ **Accepted** by <@${adminId}>`,
                footer: { text: "Handled in-game." },
              },
            ],
            components: [],
          },
        });
      }

      // --- ADMIN VERDICT BUTTONS ON MISSED WAR / APPEAL CARDS ---
      if (customId.startsWith("missed_war_approve:") || customId.startsWith("missed_war_reject:")) {
        if (!isAdminMember(interaction, env)) {
          return jsonResponse({
            type: 4,
            data: { content: "⛔ Only Co-Leaders / Admins can approve or reject missed-war appeals.", flags: 64 },
          });
        }

        const adminId = interaction.member?.user?.id || interaction.user?.id;
        const parts = customId.split(":");
        const action = parts[0];
        const rawTag = parts[1];
        const daysCsv = parts[2] || "1,2,3,4";
        const weekStr = parts[3] || "";
        const source = normalizeSocialSource(parts[4]);
        const existingEmbed = interaction.message?.embeds?.[0] || { description: "" };

        if (isCardAlreadyActioned(existingEmbed)) {
          return jsonResponse({
            type: 4,
            data: { content: "ℹ️ This appeal/excuse card has already been actioned.", flags: 64 },
          });
        }

        if (action === "missed_war_approve") {
          const ageErr = checkCardAge(interaction.message?.timestamp, 96);
          if (ageErr) {
            return jsonResponse({ type: 4, data: { content: ageErr, flags: 64 } });
          }

          const workflowInputs = {
            player_tag: rawTag,
            days: daysCsv,
            social_source: source,
          };
          if (weekStr) {
            workflowInputs.war_week = weekStr;
          }

          runInBackground((async () => {
            const gh = await dispatchWorkflow(env, "excuse_player.yml", workflowInputs);
            if (!gh.ok) {
              await sendFollowupMessage(interaction, {
                flags: 64,
                content: `❌ GitHub Error (${gh.status}): ${gh.error}`,
              });
              return;
            }
            const footerText =
              source === "instagram"
                ? "Queued in bot (Instagram social synced + deck-adjusted excuse/rejoin check — see admin channel)."
                : "Queued in bot (deck-adjusted excuse/rejoin check — see admin channel).";
            await editOriginalInteraction(interaction, {
              embeds: [
                {
                  ...existingEmbed,
                  color: 0x2ECC71,
                  description: `${existingEmbed.description}\n\n✅ **Approved & Protected** by <@${adminId}>`,
                  footer: { text: footerText },
                },
              ],
              components: [],
            });
          })());

          return jsonResponse({ type: 6 });
        }

        return jsonResponse({
          type: 7,
          data: {
            embeds: [
              {
                ...existingEmbed,
                color: 0xE74C3C,
                description: `${existingEmbed.description}\n\n❌ **Rejected** by <@${adminId}>`,
                footer: { text: "Rejected." },
              },
            ],
            components: [],
          },
        });
      }
    }

    // 4. Modal Submissions
    if (interaction.type === 5) {
      const modalId = interaction.data.custom_id;
      const userId = interaction.member?.user?.id || interaction.user?.id;
      const fields = {};
      for (const row of interaction.data.components || []) {
        for (const comp of row.components || []) {
          fields[comp.custom_id] = comp.value;
        }
      }

      // Missed War / Kick Appeal Modal (supports `modal:week:days:source`, `modal:week:days`, and legacy `modal:days`)
      if (modalId && modalId.startsWith("missed_war_modal:")) {
        const tag = normalizeCRTag(fields.player_tag);
        if (!tag) {
          return jsonResponse({
            type: 4,
            data: {
              flags: 64,
              content:
                `❌ **Invalid Player Tag:** \`${(fields.player_tag || "").trim()}\`\n` +
                `Enter **only the Clash Royale tag** (valid characters: \`0 2 8 9 P Y L Q G R J C U V\` — note: use zero \`0\`, not letter \`O\`).`,
            },
          });
        }

        const modalParts = modalId.split(":");
        let weekStr = "";
        let daysCsv = "1,2,3,4";
        let source = "discord";
        if (modalParts.length >= 4) {
          weekStr = modalParts[1] || "";
          daysCsv = normalizeDaysCsv([modalParts[2] || "1,2,3,4"]);
          source = normalizeSocialSource(modalParts[3]);
        } else if (modalParts.length === 3) {
          weekStr = modalParts[1] || "";
          daysCsv = normalizeDaysCsv([modalParts[2] || "1,2,3,4"]);
        } else {
          daysCsv = normalizeDaysCsv([modalParts[1] || "1,2,3,4"]);
        }

        const isIg = source === "instagram";
        const daysLabel = formatBattleDaysLabel(daysCsv);
        const weekLine = weekStr ? `**War Week:** ${formatWarWeekLabel(weekStr)}\n` : "";
        const reasonText = (fields.reason || "").trim();

        runInBackground((async () => {
          try {
            // Upgrade B: Auto-verify recent 2-week exit record on the card
            const exitHistory = await fetchExitHistory(env, 2500);
            const exitRec = getFreshExitRecord(exitHistory, tag);
            const isKickAppeal = Boolean(exitRec && exitRec.appeal_required && !exitRec.appeal_approved);
            const exitLine = exitRec ? `\n**📋 Bot Exit Record:** ${formatExitRecordCompact(exitRec)}` : "";

            const proxySuffix = isIg ? " (IG Proxy)" : "";
            const cardTitle = (isKickAppeal ? "🔄 Missed War Kick Appeal" : "📝 Missed War Excuse / Appeal") + proxySuffix;
            const cardFooter = isKickAppeal
              ? "Co-Leaders: Approving runs deck-adjusted score & safety checks (grants 72h pass if Green/Orange, blocks if still Red)."
              : "Co-Leaders: Tap Approve & Protect or Reject.";
            const submitterLines = isIg
              ? `**Submitted By (IG Proxy):** <@${userId}>\n**Social Source:** Instagram (\`[IG]\`)\n`
              : `**Discord Member:** <@${userId}>\n`;

            await editOriginalInteraction(interaction, {
              allowed_mentions: { parse: [] },
              embeds: [
                {
                  title: cardTitle,
                  color: 0xE67E22,
                  description:
                    `${submitterLines}` +
                    `**Player Tag:** \`${tag}\`\n` +
                    `${weekLine}` +
                    `**Battle Day(s):** ${daysLabel}\n` +
                    `**Reason:** ${reasonText}\n` +
                    `**Next Week Commitment:** ✅ Confirmed (minimum required war medals)` +
                    `${exitLine}`,
                  footer: { text: cardFooter },
                  timestamp: new Date().toISOString(),
                },
              ],
              components: [
                {
                  type: 1,
                  components: [
                    {
                      type: 2,
                      style: 3,
                      custom_id: `missed_war_approve:${tag}:${daysCsv}:${weekStr}:${source}`,
                      label: "Approve & Protect",
                      emoji: { name: "✅" },
                    },
                    {
                      type: 2,
                      style: 4,
                      custom_id: `missed_war_reject:${tag}:${daysCsv}:${weekStr}:${source}`,
                      label: "Reject",
                      emoji: { name: "❌" },
                    },
                  ],
                },
              ],
            });
          } catch {
            await deleteOriginalInteraction(interaction);
            await sendFollowupMessage(interaction, {
              flags: 64,
              content: "⚠️ Temporary error submitting your appeal card. Please try again.",
            });
          }
        })());

        return jsonResponse({ type: 5 });
      }

      // Join / Rejoin Myself Modal (Committed Fast-Track + IG Proxy + Upgrade A Instant Guidance)
      if (modalId === "join_self_modal" || (modalId && modalId.startsWith("join_self_modal:"))) {
        const source = normalizeSocialSource(modalId.split(":")[1]);
        const isIg = source === "instagram";
        const tag = normalizeCRTag(fields.player_tag);
        if (!tag) {
          return jsonResponse({
            type: 4,
            data: {
              flags: 64,
              content:
                `❌ **Invalid Player Tag:** \`${(fields.player_tag || "").trim()}\`\n` +
                `Enter **only the Clash Royale tag** (valid characters: \`0 2 8 9 P Y L Q G R J C U V\` — note: use zero \`0\`, not letter \`O\`).`,
            },
          });
        }

        runInBackground((async () => {
          try {
            // Upgrade A: Block unappealed former members privately with exact appeal instructions
            const exitHistory = await fetchExitHistory(env, 2000);
            const exitRec = getFreshExitRecord(exitHistory, tag);
            if (exitRec && exitRec.appeal_required && !exitRec.appeal_approved) {
              const leftStr = formatIstDateFromIso(exitRec.left_at);
              const scoreStr = formatExitScore(exitRec);
              const decksLine = exitRec.day_breakdown ? `\n• **Battle Day Decks:** ${exitRec.day_breakdown}` : "";
              await deleteOriginalInteraction(interaction);
              await sendFollowupMessage(interaction, {
                flags: 64,
                content:
                  `⚠️ **Appeal Required Before Rejoining (\`${tag}\`)**\n` +
                  `Our records show \`${tag}\` left / was kicked on **${leftStr}** — ${exitRec.phase_label || "Recent War"}.\n` +
                  `• **Status & Score at Exit:** ${statusEmoji(exitRec.status_at_exit)} **${exitRec.status_at_exit || "Not Green"}** (${scoreStr})${decksLine}\n\n` +
                  `👉 Please submit the appeal in **${APPEALS_CHANNEL}** instead by selecting:\n` +
                  `• **War Week:** \`${exitRec.appeal_war_week_label || "Relevant War Week"}\`\n` +
                  `• **Battle Day(s):** \`${exitRec.appeal_days_label || "Full War (All Battle Days)"}\`\n\n` +
                  `*Once a Co-Leader approves the appeal there, the bot recalculates your score & grants a 72h rejoin pass if eligible — no need to apply here again.*`,
              });
              return;
            }

            const gh = await dispatchWorkflow(env, "vet_applicant.yml", {
              player_tag: tag,
              committed: "true",
            });
            if (!gh.ok) {
              await deleteOriginalInteraction(interaction);
              await sendFollowupMessage(interaction, {
                flags: 64,
                content: `❌ GitHub Error (${gh.status}): ${gh.error}`,
              });
              return;
            }

            const submitterLines = isIg
              ? `**Submitted By (IG Proxy):** <@${userId}>\n**Social Source:** Instagram (\`[IG]\`)\n`
              : `**Discord Member:** <@${userId}>\n`;

            await editOriginalInteraction(interaction, {
              allowed_mentions: { parse: [] },
              embeds: [
                {
                  title: isIg ? "🙋 Committed Join / Rejoin Request (IG Proxy)" : "🙋 Committed Join / Rejoin Request",
                  color: 0x3498DB,
                  description:
                    `${submitterLines}` +
                    `**Player Tag:** \`${tag}\`\n` +
                    `**War Medal Commitment:** ✅ Confirmed\n` +
                    `**Auto Safety Check:** 🔎 Spy Check, Exit History & Today's War Decks queued in admin channel.`,
                  footer: { text: "Co-Leaders: Accept in-game, then tap Approve & Set Safe." },
                  timestamp: new Date().toISOString(),
                },
              ],
              components: [
                {
                  type: 1,
                  components: [
                    {
                      type: 2,
                      style: 3,
                      custom_id: `join_self_approve:${tag}:${source}`,
                      label: "Approve & Set Safe",
                      emoji: { name: "✅" },
                    },
                    {
                      type: 2,
                      style: 4,
                      custom_id: `join_self_reject:${tag}:${source}`,
                      label: "Reject",
                      emoji: { name: "❌" },
                    },
                  ],
                },
              ],
            });
          } catch {
            await deleteOriginalInteraction(interaction);
            await sendFollowupMessage(interaction, {
              flags: 64,
              content: "⚠️ Temporary error processing your join request. Please try again.",
            });
          }
        })());

        return jsonResponse({ type: 5 });
      }

      // Forward In-Game Request Modal (Full Standard Vet)
      if (modalId === "join_forward_modal") {
        const tag = normalizeCRTag(fields.player_tag);
        if (!tag) {
          return jsonResponse({
            type: 4,
            data: {
              flags: 64,
              content:
                `❌ **Invalid Player Tag:** \`${(fields.player_tag || "").trim()}\`\n` +
                `Enter **only the Clash Royale tag** (valid characters: \`0 2 8 9 P Y L Q G R J C U V\` — note: use zero \`0\`, not letter \`O\`).`,
            },
          });
        }

        runInBackground((async () => {
          try {
            const gh = await dispatchWorkflow(env, "vet_applicant.yml", {
              player_tag: tag,
              committed: "false",
            });
            if (!gh.ok) {
              await deleteOriginalInteraction(interaction);
              await sendFollowupMessage(interaction, {
                flags: 64,
                content: `❌ GitHub Error (${gh.status}): ${gh.error}`,
              });
              return;
            }

            await editOriginalInteraction(interaction, {
              allowed_mentions: { parse: [] },
              embeds: [
                {
                  title: "🛡️ Forwarded In-Game Join Request",
                  color: 0x95A5A6,
                  description:
                    `**Forwarded By:** <@${userId}>\n` +
                    `**Applicant Tag:** \`${tag}\`\n` +
                    `**Auto Vetting:** 🔎 Full vetting & Exit History report queued in admin channel.`,
                  footer: { text: "Co-Leaders: Handle in-game, then mark Accepted or Rejected." },
                  timestamp: new Date().toISOString(),
                },
              ],
              components: [
                {
                  type: 1,
                  components: [
                    {
                      type: 2,
                      style: 3,
                      custom_id: `join_fwd_accept:${tag}`,
                      label: "Accepted",
                      emoji: { name: "✅" },
                    },
                    {
                      type: 2,
                      style: 4,
                      custom_id: `join_fwd_reject:${tag}`,
                      label: "Rejected",
                      emoji: { name: "❌" },
                    },
                  ],
                },
              ],
            });
          } catch {
            await deleteOriginalInteraction(interaction);
            await sendFollowupMessage(interaction, {
              flags: 64,
              content: "⚠️ Temporary error forwarding join request. Please try again.",
            });
          }
        })());

        return jsonResponse({ type: 5 });
      }
    }

    return jsonResponse({ type: 4, data: { content: "Unhandled interaction.", flags: 64 } });
  },
};

// ==========================================
// HELPERS
// ==========================================
function jsonResponse(obj) {
  return new Response(JSON.stringify(obj), {
    headers: { "Content-Type": "application/json" },
  });
}

function isAdminMember(interaction, env) {
  const perms = BigInt(interaction.member?.permissions || "0");
  if ((perms & 8n) === 8n) return true;
  if (env.ADMIN_ROLE_ID && (interaction.member?.roles || []).includes(env.ADMIN_ROLE_ID)) {
    return true;
  }
  return false;
}

function isCardAlreadyActioned(embed) {
  const desc = embed?.description || "";
  return (
    desc.includes("✅ **Approved") ||
    desc.includes("✅ **Accepted") ||
    desc.includes("❌ **Rejected")
  );
}

function normalizeSocialSource(raw) {
  return String(raw || "").trim().toLowerCase() === "instagram" ? "instagram" : "discord";
}

function normalizeCRTag(raw) {
  if (!raw) return null;
  const clean = raw.trim().toUpperCase().replace(/^#+/, "");
  if (!/^[0289PYLQGRJCUV]{3,15}$/.test(clean)) return null;
  return `#${clean}`;
}

function normalizeDaysCsv(values) {
  const set = new Set();
  for (const val of values || []) {
    for (const part of String(val).split(",")) {
      const n = Number(part.trim());
      if (Number.isInteger(n) && n >= 1 && n <= 4) {
        set.add(n);
      }
    }
  }
  const sorted = [...set].sort((a, b) => a - b);
  return sorted.length ? sorted.join(",") : "1,2,3,4";
}

function toYmdUtc(dateObj) {
  const y = dateObj.getUTCFullYear();
  const m = String(dateObj.getUTCMonth() + 1).padStart(2, "0");
  const d = String(dateObj.getUTCDate()).padStart(2, "0");
  return `${y}-${m}-${d}`;
}

function addUtcDays(baseDate, deltaDays) {
  return new Date(Date.UTC(
    baseDate.getUTCFullYear(),
    baseDate.getUTCMonth(),
    baseDate.getUTCDate() + deltaDays
  ));
}

function formatWarWeekLabel(ymd) {
  if (!ymd || !/^\d{4}-\d{2}-\d{2}$/.test(ymd)) return ymd || "Current War";
  const [y, m, d] = ymd.split("-").map(Number);
  const thu = new Date(Date.UTC(y, m - 1, d));
  const mon = new Date(Date.UTC(y, m - 1, d + 4));
  const fmt = dt => `${MONTH_NAMES[dt.getUTCMonth()]} ${String(dt.getUTCDate()).padStart(2, "0")}`;
  return `${fmt(thu)} – ${fmt(mon)}`;
}

function getBattleDayOptions(ymd) {
  const hasValidWeek = Boolean(ymd && /^\d{4}-\d{2}-\d{2}$/.test(ymd));
  let baseThu = null;
  if (hasValidWeek) {
    const [y, m, d] = ymd.split("-").map(Number);
    baseThu = new Date(Date.UTC(y, m - 1, d));
  }
  const fmtDate = dt => `${MONTH_NAMES[dt.getUTCMonth()]} ${String(dt.getUTCDate()).padStart(2, "0")}`;

  const dayOpts = [1, 2, 3, 4].map(dayNum => {
    const info = BATTLE_DAY_RANGES[dayNum];
    let label = `Battle Day ${dayNum} (${info.startDay}–${info.endDay})`;
    if (baseThu) {
      const startDt = addUtcDays(baseThu, info.offset);
      const endDt = addUtcDays(baseThu, info.offset + 1);
      label = `Battle Day ${dayNum} (${info.startDay} ${fmtDate(startDt)} – ${info.endDay} ${fmtDate(endDt)})`;
    }
    return {
      label,
      value: String(dayNum),
      description: `${info.startDay} ~3:30 PM → ${info.endDay} ~3:30 PM IST`,
    };
  });

  return [
    {
      label: "Full War / Post-War Kick (All 4 Days)",
      value: "1,2,3,4",
      description: "Missed full war, Day 3 early finish, or post-Day-4 kick appeal",
    },
    ...dayOpts,
  ];
}

function formatBattleDaysLabel(daysCsv) {
  const dayNums = String(daysCsv || "")
    .split(",")
    .map(s => Number(s.trim()))
    .filter(n => n >= 1 && n <= 4);
  if (!dayNums.length || dayNums.length === 4) {
    return "All Battle Days (1–4, Thu–Mon)";
  }
  return dayNums
    .map(d => {
      const info = BATTLE_DAY_RANGES[d];
      return info ? `Battle Day ${d} (${info.startDay}–${info.endDay})` : `Battle Day ${d}`;
    })
    .join(", ");
}

function getWarWeekOptions() {
  const istNow = new Date(Date.now() + IST_OFFSET_MS);
  const day = istNow.getUTCDay(); // 0=Sun, 1=Mon, 2=Tue, 3=Wed, 4=Thu, 5=Fri, 6=Sat
  const hour = istNow.getUTCHours();
  const todayIst = new Date(Date.UTC(istNow.getUTCFullYear(), istNow.getUTCMonth(), istNow.getUTCDate()));

  const makeOpt = (prefix, thuDate, description) => {
    const ymd = toYmdUtc(thuDate);
    return {
      label: `${prefix} (${formatWarWeekLabel(ymd)})`,
      value: ymd,
      description,
    };
  };

  if (day === 1) {
    // Monday: reset drifts around 3:18–3:45 PM IST; include ending war, upcoming war & full 2-week history
    const endedThu = addUtcDays(todayIst, -4);
    const upcomingThu = addUtcDays(todayIst, 3);
    const prevThu = addUtcDays(todayIst, -11);
    if (hour < 15) {
      const twoWarsAgoThu = addUtcDays(todayIst, -18);
      return [
        makeOpt("Ending / Just-Ended War", endedThu, "Day 4 excuse, Day 3 early-finish, or kick appeal"),
        makeOpt("Previous War", prevThu, "Appeal a kick from last week's war"),
        makeOpt("2 Wars Ago", twoWarsAgoThu, "Appeal an earlier kick within 2 weeks"),
        makeOpt("Upcoming War", upcomingThu, "Advance excuse for this week's Battle Days"),
      ];
    }
    const nextThu = addUtcDays(todayIst, 10);
    return [
      makeOpt("Just-Ended / Ending War", endedThu, "Appeal the war just ended (avoid kick or rejoin)"),
      makeOpt("Upcoming War", upcomingThu, "Excuse Battle Days in this week's upcoming war"),
      makeOpt("2 Wars Ago", prevThu, "Appeal a kick from two war weeks ago"),
      makeOpt("Next Week's War", nextThu, "Advance excuse for next week's war"),
    ];
  }

  if (day === 2 || day === 3) {
    // Tue, Wed (Training Days)
    const upcomingThu = addUtcDays(todayIst, 4 - day);
    const prevThu = addUtcDays(upcomingThu, -7);
    const twoWarsAgoThu = addUtcDays(upcomingThu, -14);
    const nextThu = addUtcDays(upcomingThu, 7);
    return [
      makeOpt("Previous War", prevThu, "Appeal the war that just ended (avoid kick or rejoin)"),
      makeOpt("Upcoming War", upcomingThu, "Excuse Battle Days in this week's war"),
      makeOpt("2 Wars Ago", twoWarsAgoThu, "Appeal a kick from two war weeks ago"),
      makeOpt("Next Week's War", nextThu, "Advance excuse for next week's war"),
    ];
  }

  if (day === 0) {
    // Sunday (Battle Day 4 or Day 4 after Day 3 Early Finish)
    const currThu = addUtcDays(todayIst, -3);
    const prevThu = addUtcDays(currThu, -7);
    const twoWarsAgoThu = addUtcDays(currThu, -14);
    const nextThu = addUtcDays(currThu, 7);
    return [
      makeOpt("Current / Just-Ended War", currThu, "Day 4 excuse, Day 3 early-finish, or mid-war kick appeal"),
      makeOpt("Previous War", prevThu, "Appeal a kick from last week's war"),
      makeOpt("2 Wars Ago", twoWarsAgoThu, "Appeal an earlier kick within 2 weeks"),
      makeOpt("Next Week's War", nextThu, "Advance excuse for next week's war"),
    ];
  }

  // Thu (4), Fri (5), Sat (6) — Battle Days 1–3
  const currThu = addUtcDays(todayIst, -(day - 4));
  const prevThu = addUtcDays(currThu, -7);
  const twoWarsAgoThu = addUtcDays(currThu, -14);
  const nextThu = addUtcDays(currThu, 7);
  return [
    makeOpt("Current War", currThu, "Excuse Battle Days in this war (or mid-war kick appeal)"),
    makeOpt("Previous War", prevThu, "Appeal a kick from last week's war"),
    makeOpt("2 Wars Ago", twoWarsAgoThu, "Appeal an earlier kick within 2 weeks"),
    makeOpt("Next Week's War", nextThu, "Advance excuse for next week's war"),
  ];
}

function statusEmoji(status) {
  return { Red: "🔴", Orange: "🟠", Green: "🟢" }[status] || "⚪";
}

function formatIstDateFromIso(isoStr) {
  if (!isoStr) return "Recently";
  const ms = new Date(isoStr).getTime();
  if (!Number.isFinite(ms)) return "Recently";
  const ist = new Date(ms + IST_OFFSET_MS);
  const mon = MONTH_NAMES[ist.getUTCMonth()];
  const day = String(ist.getUTCDate()).padStart(2, "0");
  const hr24 = ist.getUTCHours();
  const min = String(ist.getUTCMinutes()).padStart(2, "0");
  const ampm = hr24 >= 12 ? "PM" : "AM";
  const hr12 = String(hr24 % 12 || 12).padStart(2, "0");
  return `${mon} ${day}, ${hr12}:${min} ${ampm} IST`;
}

function formatExitScore(rec) {
  if (rec.was_projected && rec.projected_score != null) {
    return `${rec.actual_score ?? 0}→${rec.projected_score} medals [${rec.avail_days}/${rec.eval_days}d]`;
  }
  if (rec.projected_score != null) {
    return `${rec.projected_score} medals`;
  }
  return "Unvetted";
}

function formatExitRecordCompact(rec) {
  const leftStr = formatIstDateFromIso(rec.left_at);
  const emoji = statusEmoji(rec.status_at_exit);
  const score = formatExitScore(rec);
  const decks = rec.day_breakdown ? ` | ${rec.day_breakdown}` : "";
  const skip = rec.skipped_last_day ? " | Skipped decks" : "";
  const state = rec.appeal_approved ? " *(Appeal already approved)*" : (rec.appeal_required ? " *(Appeal required)*" : "");
  return `Left ${leftStr} — ${rec.phase_label || "Recent War"} | ${emoji} ${rec.status_at_exit || "Unknown"} (${score})${decks}${skip}${state}`;
}

function getFreshExitRecord(exitHistory, tag) {
  if (!exitHistory || typeof exitHistory !== "object") return null;
  const rec = exitHistory[tag];
  if (!rec) return null;
  if (rec.left_at) {
    const ms = new Date(rec.left_at).getTime();
    if (Number.isFinite(ms) && (Date.now() - ms) > EXIT_HISTORY_MAX_MS) {
      return null;
    }
  }
  return rec;
}

async function fetchExitHistory(env, timeoutMs = 2000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const url = `https://api.github.com/repos/${env.GITHUB_REPO}/contents/data/exit_history.json?ref=main`;
    const resp = await fetch(url, {
      method: "GET",
      headers: {
        Authorization: `Bearer ${env.GITHUB_TOKEN}`,
        Accept: "application/vnd.github.raw+json",
        "User-Agent": "cw2-discord-worker",
      },
      signal: controller.signal,
    });
    if (!resp.ok) return null;
    return await resp.json();
  } catch {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

function checkCardAge(messageTimestamp, maxHours) {
  if (!messageTimestamp) {
    return `⚠️ **Card Timestamp Missing:** Could not verify how old this request is. Ask the player to submit a fresh request or use \`/score\` manually.`;
  }
  const tsMs = new Date(messageTimestamp).getTime();
  if (!Number.isFinite(tsMs)) {
    return `⚠️ **Card Timestamp Invalid:** Could not verify how old this request is. Ask the player to submit a fresh request or use \`/score\` manually.`;
  }
  const ageHours = (Date.now() - tsMs) / 36e5;
  if (ageHours > maxHours) {
    const daysOld = Math.floor(ageHours / 24);
    return `⚠️ **Card Expired (${daysOld}d old):** This request is older than ${maxHours}h and cannot be auto-approved. Ask the player to submit a fresh request or use \`/score\` manually.`;
  }
  return null;
}

async function editOriginalInteraction(interaction, payload) {
  const url = `https://discord.com/api/v10/webhooks/${interaction.application_id}/${interaction.token}/messages/@original`;
  await fetch(url, {
    method: "PATCH",
    headers: {
      "Content-Type": "application/json",
      "User-Agent": "cw2-discord-worker",
    },
    body: JSON.stringify(payload),
  });
}

async function deleteOriginalInteraction(interaction) {
  const url = `https://discord.com/api/v10/webhooks/${interaction.application_id}/${interaction.token}/messages/@original`;
  await fetch(url, {
    method: "DELETE",
    headers: {
      "User-Agent": "cw2-discord-worker",
    },
  });
}

async function sendFollowupMessage(interaction, payload) {
  const url = `https://discord.com/api/v10/webhooks/${interaction.application_id}/${interaction.token}`;
  await fetch(url, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "User-Agent": "cw2-discord-worker",
    },
    body: JSON.stringify(payload),
  });
}

async function dispatchWorkflow(env, workflowFile, inputs) {
  const url = `https://api.github.com/repos/${env.GITHUB_REPO}/actions/workflows/${workflowFile}/dispatches`;
  const resp = await fetch(url, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.GITHUB_TOKEN}`,
      Accept: "application/vnd.github+json",
      "User-Agent": "cw2-discord-worker",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ ref: "main", inputs }),
  });
  if (resp.ok) return { ok: true };
  return { ok: false, status: resp.status, error: (await resp.text()).slice(0, 150) };
}

function hexToUint8Array(hex) {
  const arr = new Uint8Array(hex.length / 2);
  for (let i = 0; i < arr.length; i++) {
    arr[i] = parseInt(hex.slice(i * 2, i * 2 + 2), 16);
  }
  return arr;
}

async function verifyDiscordSignature(body, signature, timestamp, publicKeyHex) {
  try {
    const key = await crypto.subtle.importKey(
      "raw",
      hexToUint8Array(publicKeyHex),
      { name: "Ed25519" },
      false,
      ["verify"]
    );
    const data = new TextEncoder().encode(timestamp + body);
    return await crypto.subtle.verify("Ed25519", key, hexToUint8Array(signature), data);
  } catch {
    return false;
  }
}
