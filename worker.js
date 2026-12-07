export default {
  async fetch(request, env) {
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
        const gh = await dispatchWorkflow(env, "manual_score.yml", {
          player_tag: tag,
          medals: String(options.medals),
        });
        return jsonResponse({
          type: 4,
          data: {
            flags: 64,
            content: gh.ok
              ? `✅ Queued manual score **${options.medals}** for \`${tag}\`.`
              : `❌ GitHub Error (${gh.status}): ${gh.error}`,
          },
        });
      }

      if (cmd === "social") {
        const tag = normalizeCRTag(options.tag);
        if (!tag) {
          return jsonResponse({ type: 4, data: { content: `❌ Invalid player tag: \`${options.tag}\``, flags: 64 } });
        }
        const gh = await dispatchWorkflow(env, "update_social.yml", {
          player_tag: tag,
          status: String(options.status),
        });
        return jsonResponse({
          type: 4,
          data: {
            flags: 64,
            content: gh.ok
              ? `✅ Queued social status **${options.status}** for \`${tag}\`.`
              : `❌ GitHub Error (${gh.status}): ${gh.error}`,
          },
        });
      }

      if (cmd === "vet") {
        const tag = normalizeCRTag(options.tag);
        if (!tag) {
          return jsonResponse({ type: 4, data: { content: `❌ Invalid player tag: \`${options.tag}\``, flags: 64 } });
        }
        const gh = await dispatchWorkflow(env, "vet_applicant.yml", {
          player_tag: tag,
          committed: "false",
        });
        return jsonResponse({
          type: 4,
          data: {
            flags: 64,
            content: gh.ok
              ? `🔎 Queued full vetting for \`${tag}\`. Results will post in the admin channel.`
              : `❌ GitHub Error (${gh.status}): ${gh.error}`,
          },
        });
      }

      if (cmd === "report") {
        const gh = await dispatchWorkflow(env, "cw2_bot.yml", { force_report: "true" });
        return jsonResponse({
          type: 4,
          data: {
            flags: 64,
            content: gh.ok
              ? "📊 Queued live mid-day war report."
              : `❌ GitHub Error (${gh.status}): ${gh.error}`,
          },
        });
      }

      if (cmd === "setup-missed-war") {
        return jsonResponse({
          type: 4,
          data: {
            allowed_mentions: { parse: [] },
            embeds: [
              {
                title: "📝 Missed War / Absence Notice",
                color: 0xE67E22,
                description:
                  "Going to miss Battle Day attacks or already missed them? Submit an absence notice below to avoid being kicked.\n\n" +
                  "• You must confirm you will complete the clan's **minimum required war medals** next week.\n" +
                  "• Select the exact **Battle Day(s)** you missed or will miss.\n" +
                  "• Co-Leaders will tap **✅ Approve & Protect** or **❌ Reject** on your card.",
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
                    label: "Report Missed War / Absence",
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
                  "**🙋 Join / Rejoin Myself:** Joining from Discord? Confirm the minimum war medal requirement and submit your Player Tag for fast-track approval.\n\n" +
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

      // --- MISSED WAR PANEL FLOW ---
      if (customId === "missed_war_open") {
        return jsonResponse({
          type: 4,
          data: {
            flags: 64,
            content: "**Do you confirm you will complete the clan's minimum required war medals next week?**",
            components: [
              {
                type: 1,
                components: [
                  { type: 2, style: 3, custom_id: "missed_war_commit_yes", label: "Yes, I commit" },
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
            content: "❌ Absence protection requires committing to next week's minimum war medals. Submission cancelled.",
            components: [],
          },
        });
      }

      if (customId === "missed_war_commit_yes") {
        return jsonResponse({
          type: 7,
          data: {
            content: "**Select the Battle Day(s) you missed or will miss:** *(you can select multiple)*",
            components: [
              {
                type: 1,
                components: [
                  {
                    type: 3,
                    custom_id: "missed_war_days_select",
                    placeholder: "Choose Battle Day(s)...",
                    min_values: 1,
                    max_values: 4,
                    options: [
                      { label: "Battle Day 1 (Thursday)", value: "1" },
                      { label: "Battle Day 2 (Friday)", value: "2" },
                      { label: "Battle Day 3 (Saturday)", value: "3" },
                      { label: "Battle Day 4 (Sunday)", value: "4" },
                    ],
                  },
                ],
              },
            ],
          },
        });
      }

      if (customId === "missed_war_days_select") {
        const selectedDays = (interaction.data?.values || []).sort().join(",");
        return jsonResponse({
          type: 9,
          data: {
            custom_id: `missed_war_modal:${selectedDays}`,
            title: "Missed War / Absence Notice",
            components: [
              {
                type: 1,
                components: [
                  {
                    type: 4,
                    custom_id: "player_tag",
                    label: "Player Tag Only (No Name)",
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
                    placeholder: "Briefly explain why you missed or will miss war attacks...",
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
            content: "**Do you commit to completing the clan's minimum required war medals every war week?**",
            components: [
              {
                type: 1,
                components: [
                  { type: 2, style: 3, custom_id: "join_self_commit_yes", label: "Yes, I commit" },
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

      if (customId === "join_self_commit_yes") {
        return jsonResponse({
          type: 9,
          data: {
            custom_id: "join_self_modal",
            title: "Join / Rejoin Request",
            components: [
              {
                type: 1,
                components: [
                  {
                    type: 4,
                    custom_id: "player_tag",
                    label: "Player Tag Only (No Name)",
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
        const [action, rawTag] = customId.split(":");
        const existingEmbed = interaction.message?.embeds?.[0] || { description: "" };

        if (action === "join_self_approve") {
          const ageErr = checkCardAge(interaction.message?.timestamp, 72);
          if (ageErr) {
            return jsonResponse({ type: 4, data: { content: ageErr, flags: 64 } });
          }

          const gh = await dispatchWorkflow(env, "approve_joiner.yml", { player_tag: rawTag });
          if (!gh.ok) {
            return jsonResponse({
              type: 4,
              data: { content: `❌ GitHub Error (${gh.status}): ${gh.error}`, flags: 64 },
            });
          }
          return jsonResponse({
            type: 7,
            data: {
              embeds: [
                {
                  ...existingEmbed,
                  color: 0x2ECC71,
                  description: `${existingEmbed.description}\n\n✅ **Approved & Set Safe** by <@${adminId}>`,
                  footer: { text: "Pre-approved in bot (Green / SAFE_THRESHOLD + Discord social synced)." },
                },
              ],
              components: [],
            },
          });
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

      // --- ADMIN VERDICT BUTTONS ON MISSED WAR CARDS ---
      if (customId.startsWith("missed_war_approve:") || customId.startsWith("missed_war_reject:")) {
        if (!isAdminMember(interaction, env)) {
          return jsonResponse({
            type: 4,
            data: { content: "⛔ Only Co-Leaders / Admins can approve or reject missed-war notices.", flags: 64 },
          });
        }

        const adminId = interaction.member?.user?.id || interaction.user?.id;
        const [action, rawTag, daysCsv] = customId.split(":");
        const existingEmbed = interaction.message?.embeds?.[0] || { description: "" };

        if (action === "missed_war_approve") {
          const ageErr = checkCardAge(interaction.message?.timestamp, 96);
          if (ageErr) {
            return jsonResponse({ type: 4, data: { content: ageErr, flags: 64 } });
          }

          const gh = await dispatchWorkflow(env, "excuse_player.yml", {
            player_tag: rawTag,
            days: daysCsv || "1,2,3,4",
          });
          if (!gh.ok) {
            return jsonResponse({
              type: 4,
              data: { content: `❌ GitHub Error (${gh.status}): ${gh.error}`, flags: 64 },
            });
          }
          return jsonResponse({
            type: 7,
            data: {
              embeds: [
                {
                  ...existingEmbed,
                  color: 0x2ECC71,
                  description: `${existingEmbed.description}\n\n✅ **Approved & Protected** by <@${adminId}>`,
                  footer: { text: "Excused in bot for selected Battle Day(s) + EOW/50-50." },
                },
              ],
              components: [],
            },
          });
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

      // Missed War Modal (day selection encoded in custom_id)
      if (modalId && modalId.startsWith("missed_war_modal:")) {
        const tag = normalizeCRTag(fields.player_tag);
        if (!tag) {
          return jsonResponse({
            type: 4,
            data: {
              flags: 64,
              content:
                `❌ **Invalid Player Tag:** \`${(fields.player_tag || "").trim()}\`\n` +
                `Enter **only your Clash Royale tag** (valid characters: \`0 2 8 9 P Y L Q G R J C U V\` — note: use zero \`0\`, not letter \`O\`).`,
            },
          });
        }

        const daysCsv = modalId.split(":")[1] || "1,2,3,4";
        const dayNums = daysCsv.split(",").filter(Boolean);
        const daysLabel = dayNums.length === 4 ? "All Battle Days (1–4)" : dayNums.map(d => `Battle Day ${d}`).join(", ");

        return jsonResponse({
          type: 4,
          data: {
            allowed_mentions: { parse: [] },
            embeds: [
              {
                title: "📝 Missed War / Absence Notice",
                color: 0xE67E22,
                description:
                  `**Discord Member:** <@${userId}>\n` +
                  `**Player Tag:** \`${tag}\`\n` +
                  `**Excused Days Requested:** ${daysLabel}\n` +
                  `**Reason:** ${(fields.reason || "").trim()}\n` +
                  `**Next Week Commitment:** ✅ Confirmed (minimum required war medals)`,
                footer: { text: "Co-Leaders: Tap Approve & Protect or Reject." },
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
                    custom_id: `missed_war_approve:${tag}:${daysCsv}`,
                    label: "Approve & Protect",
                    emoji: { name: "✅" },
                  },
                  {
                    type: 2,
                    style: 4,
                    custom_id: `missed_war_reject:${tag}:${daysCsv}`,
                    label: "Reject",
                    emoji: { name: "❌" },
                  },
                ],
              },
            ],
          },
        });
      }

      // Join / Rejoin Myself Modal (Committed Fast-Track)
      if (modalId === "join_self_modal") {
        const tag = normalizeCRTag(fields.player_tag);
        if (!tag) {
          return jsonResponse({
            type: 4,
            data: {
              flags: 64,
              content:
                `❌ **Invalid Player Tag:** \`${(fields.player_tag || "").trim()}\`\n` +
                `Enter **only your Clash Royale tag** (valid characters: \`0 2 8 9 P Y L Q G R J C U V\` — note: use zero \`0\`, not letter \`O\`).`,
            },
          });
        }

        const gh = await dispatchWorkflow(env, "vet_applicant.yml", {
          player_tag: tag,
          committed: "true",
        });
        if (!gh.ok) {
          return jsonResponse({
            type: 4,
            data: { flags: 64, content: `❌ GitHub Error (${gh.status}): ${gh.error}` },
          });
        }

        return jsonResponse({
          type: 4,
          data: {
            allowed_mentions: { parse: [] },
            embeds: [
              {
                title: "🙋 Committed Join / Rejoin Request",
                color: 0x3498DB,
                description:
                  `**Discord Member:** <@${userId}>\n` +
                  `**Player Tag:** \`${tag}\`\n` +
                  `**War Medal Commitment:** ✅ Confirmed\n` +
                  `**Auto Safety Check:** 🔎 Spy Check & Today's War Decks queued in admin channel.`,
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
                    custom_id: `join_self_approve:${tag}`,
                    label: "Approve & Set Safe",
                    emoji: { name: "✅" },
                  },
                  {
                    type: 2,
                    style: 4,
                    custom_id: `join_self_reject:${tag}`,
                    label: "Reject",
                    emoji: { name: "❌" },
                  },
                ],
              },
            ],
          },
        });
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

        const gh = await dispatchWorkflow(env, "vet_applicant.yml", {
          player_tag: tag,
          committed: "false",
        });
        if (!gh.ok) {
          return jsonResponse({
            type: 4,
            data: { flags: 64, content: `❌ GitHub Error (${gh.status}): ${gh.error}` },
          });
        }

        return jsonResponse({
          type: 4,
          data: {
            allowed_mentions: { parse: [] },
            embeds: [
              {
                title: "🛡️ Forwarded In-Game Join Request",
                color: 0x95A5A6,
                description:
                  `**Forwarded By:** <@${userId}>\n` +
                  `**Applicant Tag:** \`${tag}\`\n` +
                  `**Auto Vetting:** 🔎 Full vetting report queued in admin channel.`,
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
          },
        });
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

function normalizeCRTag(raw) {
  if (!raw) return null;
  const clean = raw.trim().toUpperCase().replace(/^#+/, "");
  if (!/^[0289PYLQGRJCUV]{3,15}$/.test(clean)) return null;
  return `#${clean}`;
}

function checkCardAge(messageTimestamp, maxHours) {
  if (!messageTimestamp) return null;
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
    arr[i] = parseInt(hex.substr(i * 2, 2), 16);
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
