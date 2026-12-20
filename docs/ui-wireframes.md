# ComicForge module wireframes

These are proposed screens for design review. The routes and actions below describe intended UI, not shipped capabilities.

## Shared frame

```text
ComicForge                              Dashboard · Diagnostics · Settings · Lock
────────────────────────────────────────────────────────────────────────────────
[Module mark] Page title                                     [Primary action]
[Overview] [Work queue] [History]              ← use only the sections needed

[Current run or next useful action]
[Filters] [Results with plain-language status and reason]
[Selected result details or next step]
────────────────────────────────────────────────────────────────────────────────
ComicForge
```

- The root `+layout.svelte` supplies the header, footer, theme, content width, and shared card surfaces. It owns headings for Dashboard, Diagnostics, and Settings. Module routes supply their own title inside the same frame.
- A nested `+layout.svelte` can supply the module title, existing module icon, and local navigation when multiple routes share them. A single-screen module can start with one `+page.svelte`.
- Dashboard answers what's happening now. Module pages handle normal work. Diagnostics owns failed jobs, held deliveries, retry and recovery actions, and reports. Settings owns persistent defaults and credentials.
- On narrow screens, controls wrap above the results. Show status in text, give each screen useful loading and empty states, and keep the selected item visible as users move between list and detail.

## ForgeTag · Metadata

```text
ForgeTag                                                  [Run preview]
[Library ▾] [Search title] [Result ▾]                       [Current cycle]
Comic                 Match             Proposed changes        Result
Selected comic       Source and issue  Field-by-field preview  [Open detail]
```

Use the detail view for current and proposed metadata, mapping evidence, and the reason an ambiguous item went to review. Link failed or held items to Diagnostics. Respect the operator's processing mode and existing write safeguards.

## ForgeAudit · Library health

```text
ForgeAudit                                                [Run audit]
[Findings] [Retention]
[Library ▾] [Finding type ▾] [Status ▾]
Item                  Finding           Reason                  [Inspect]
```

Show why a file needs review and what the operator can do. The Retention view shows the active mode, candidates, Keep-list protection, and history. Permanent retention policy belongs in Settings.

## ForgeOptimize · Archive size

```text
ForgeOptimize                                             [Preview selection]
[Library ▾] [Format ▾] [Minimum size]
Archive               Current size      Estimated savings       State
Selected archive     Proposed output   Validation results      [View preview]
```

Separate estimates from measured savings. Show verification results and source disposition in the detail view before any eligible write. Display a clear pending, running, verified, or failed result.

## ForgeLists · Reading lists

```text
ForgeLists                                                [Import list]
List name             Matched entries   Missing entries         [Open]
───────────────────────────────────────────────────────────────────────────────
Selected list         [Read order] [Unmatched entries]          [Export CBL]
Position              Issue             Local match             [Review]
```

Treat Kavita as the library and reading-list source for the supported flow. Focus this view on inspecting matches, preserving order, and importing or exporting lists where supported. Make missing and ambiguous matches visible before export.

## ForgeSync · Integrations and transfers

```text
ForgeSync                                                 [Preview transfer]
[Source ▾] [Destination ▾] [Library or list ▾]
Item                  Source match      Destination match       Proposed action
Latest run            Direction         Delivered / needs review
```

Show which system owns each field and what an action would send. Link connection setup to Settings and failed deliveries to Diagnostics. Surface proposed transfer actions before execution where supported.
