# Navigation and screen ownership

The LCP interface keeps six top-level destinations. Each screen has one clear job,
and each editable object has one owner.

| Area | URL | What it answers |
|---|---|---|
| Overview | `/` | Is everything healthy, and what changed? |
| Traffic | `/traffic` | What is running, what happened, and what evidence exists? |
| Spend & Alerts | `/spend` | What is being used, what is budgeted, and what is firing? |
| Profiles | `/profiles` | Which gateway profiles exist, and how does each route? |
| Providers | `/providers` | Which upstream endpoints exist, and are they healthy? |
| Settings | `/settings` | What gateway-wide policy is in force? |

## Tabs

| Page | Tabs |
|---|---|
| Traffic | Live & Conversations · Requests · Routing decisions · Audit & Evidence |
| Spend & Alerts | Usage & Balances · Budgets · Alerts |
| Providers | Registry · Health & Failovers · Model Capabilities |
| Profile detail | Chain & Routing · Tools & Budget · API Keys |

## One owner per control

- **Profile configuration** lives on the profile's own tabs. The profile dialog is
  for creating a new profile; it doesn't duplicate the edit forms.
- **Usage-cache refresh** lives in Spend › Usage › Cost data refresh. Settings
  links there instead of offering a second set of controls.
- **Routing decisions** use that name everywhere. The Traffic tab, profile detail,
  and legacy redirects all point at the same log.
- **Provider credit floors** are labelled separately from budget alert thresholds,
  so the same word does not mean two different settings.
- **Audit history** lives once, under Traffic › Audit & Evidence. Settings links
  to it rather than rendering a second audit table.

## Legacy URLs

Old bookmarks keep working and land on the owning surface:

| Old URL | Destination |
|---|---|
| `/conversations`, `/activity?tab=conversations` | `/traffic` (filters preserved) |
| `/activity`, `/logs` | `/traffic?tab=requests` |
| `/logs?view=providers` | `/traffic?tab=decisions` |
| `/alerts` | `/spend?tab=alerts` |
| `/keys` | `/profiles` |
| `/routing-definitions` | `/profiles` |
| `/models` | `/providers?tab=capabilities` |

## What changed in this release

- The Providers first tab is called **Registry**, matching the page's purpose.
- Traffic's **Routing log** tab is now **Routing decisions**.
- Spend's **Alerts & Thresholds** tab is now **Alerts**, with provider credit floors
  named explicitly inside it.
- Profile cards are grouped by kind — **Gateway profiles** and **Gateway-only
  profiles** — rather than by an arbitrary name prefix.
- The dead estate-wide routing pane and its unused client script were removed;
  routing configuration stays on the profile Chain & Routing tab.
