# n8n Workflows

## `matchflow-main.json`

Full Quest #2 automatic flow:

```
▶ Manual (demo)  ──┐
Every 6 hours    ──┼──► ⚙️ Config ──► RSS ──► Brain ──► Score >= 80?
```

**Setup guide:** [docs/N8N_SETUP.md](../../docs/N8N_SETUP.md)

### Quick import

1. n8n → Import `matchflow-main.json`
2. Edit **⚙️ Config** → paste your `BRAIN_API_KEY`
3. **Test workflow** via **▶ Manual (demo)**
4. Toggle **Active** for schedule

### Demo tip

Add a **Limit** node (max 1 item) between RSS and Brain when testing — saves OpenAI credits.

---

## `matchflow-market-intelligence.json`

Weekly career-intelligence flow (RSS or manual batch → Brain `/api/v1/market-analysis` → Notion Learning KB upsert → Telegram weekly report).

### 1. Create the Notion Learning Database

Create a **separate** Notion database (do not modify the Job Hunting database) with these exact property names and types:

| Property | Type | Options / Notes |
| --- | --- | --- |
| `Skill` | Title | Normalized skill name (upsert key) |
| `Frequency (%)` | Number | Market frequency percentage |
| `Jobs Count` | Number | Unique jobs mentioning the skill |
| `Required Count` | Number | Jobs listing the skill as required |
| `Preferred Count` | Number | Jobs listing the skill as preferred |
| `Evidence Level` | Select | `demonstrated`, `partial`, `none` |
| `Priority Score` | Number | Demand-and-gap priority score |
| `Learning Topics` | Text (`rich_text`) | Bullet list of topics |
| `Resources` | Text (`rich_text`) | AI-suggested resource links |
| `Mini Project` | Text (`rich_text`) | Scoped project & deliverables |
| `Status` | Select | `To Learn`, `In Progress`, `Completed` |
| `Last Analyzed` | Date | ISO date (`YYYY-MM-DD`) |

Share this database with your existing Notion integration (Connections → Add connection) and copy its 32-character database ID.

### 2. Create n8n Credentials (no secrets in workflow JSON)

In n8n → **Credentials**:
1. **Header Auth** named `MatchFlow Brain API Key`:
   - Name: `X-API-Key`
   - Value: your `BRAIN_API_KEY`
2. **Header Auth** named `Notion API Key`:
   - Name: `Authorization`
   - Value: `Bearer <your-notion-integration-secret>`
3. **Telegram API** named `MatchFlow Telegram Bot`:
   - Access Token: your `TELEGRAM_BOT_TOKEN`

### 3. Import & Configure

1. n8n → **Import from File** → select `n8n/workflows/matchflow-market-intelligence.json`.
2. Attach the 3 credentials above to the Brain HTTP node, the 3 Notion HTTP nodes, and the 2 Telegram nodes.
3. Open **⚙️ Config** and set:
   - `brainUrl` (your Render URL or local FastAPI URL)
   - `notionLearningDbId` (the Learning database ID)
   - `telegramChatId` (your Telegram numeric chat ID)
   - Optional: set `useManualBatch = true` and paste a JSON array of real job objects (`[{"job_text": "...", "job_url": "...", "title": "...", "company": "..."}]`) into `manualJobsJson` for quick demo runs.
4. Click **Test workflow** via **▶ Manual Trigger (Demo)**, then toggle **Active** for the weekly schedule (Mondays 09:00).
