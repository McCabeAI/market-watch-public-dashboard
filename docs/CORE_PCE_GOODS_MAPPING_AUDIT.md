# Core goods mapping audit (December 10, 2026)

This audit checks the goods lines called out for the November CPI packet against the frozen BEA component source text, the committed series registry, and the frozen BLS Table 2 rows in `tests/core_pce_release/fixtures/november_2026_release_research.json`. It does not change a mapping. Live BLS item catalog and news-release pages returned HTTP 403 to this environment (bot policy), so no new series id was added from a live catalog.

Cervantes' post-CPI goods contribution (+3.8bp on a 0.293% nowcast) is comparison evidence only. It is not a target and was not used to accept or reject a mapping.

## Software and accessories (line 50)

BEA source text is a composite, not a single CPI item: fixed-weighted CPI for computer software and accessories, plus PPIs for game software publishing and for hosting / ASP / other IT infrastructure. Seasonal status is `SA by BEA`. Policy is `mixed_legs_required`. Signed weight in the frozen packet is about 1.261% of core PCE.

Table 2 prints an NSA row, "Computer software and accessories". The last three rates are September 0.4, October −1.5, November 0.1. That row is one CPI leg, unadjusted. Applying it as the BEA line would drop the two PPI legs and BEA's own seasonal adjustment. The registry has no verified series on line 50. The neighboring CPI line 49 (personal computers and peripherals, `CUUR0000SEEE01`, NSA) is a different item, "Computers, peripherals, and smart home assistants", and is not the software composite.

No mapping change. Line 50 stays carried until both the CPI leg and the PPI legs are observed and BEA's seasonal treatment is explicit.

## Recreational goods

| Line | BEA seasonal | Registry | Treatment |
| --- | --- | --- | --- |
| 52 Sporting equipment | NSA | `CUUR0000SERC02` U, reference | NSA direct only after identity admission |
| 55, 57–59 Bicycles and other recreational vehicles | NSA | Sports vehicles including bicycles, one shared NSA series | Same series, not a second weight |
| 60 Recreational books | NSA | `CUUR0000SERG02` U | NSA direct only after identity admission |
| 43–46 Audio and video media | NSA | Matching NSA titles | NSA direct only after identity admission |
| 127 Games, toys, and hobbies | SA | `CUSR0000SERE01` path, Toys, usable SA | SA direct; not filled from Table 2 |

Line 216 (spectator sports) is NSA in the BEA text but the source says "judgmental trend", so it is not a pure BLS NSA identity. It stays out of direct admission.

## Newspapers, magazines, stationery

Newspapers and periodicals (line 143) match `CUUR0000SERG01`, item "Newspapers and magazines", seasonal U. That is an exact NSA identity candidate. No change.

Stationery (line 144) is BEA seasonal SA and policy `bls_sa_direct`, source text "CPI Stationery, stationery supplies, and gift wrap". The registry leaves it unmatched (`no_exact_bls_item_name`). Table 2's NSA label is "Stationery, stationery supplies, gift wrap" (no "and"), November rate −0.3, with September 2.9 and October −1.3. Two reasons block a correction:

- The published table in the fixture is the NSA table. An SA line is not filled from an NSA row.
- The titles are not exact, and the BLS item catalog could not be retrieved (HTTP 403). A fuzzy drop of the word "and" is not an authoritative alias.

Line 144 stays carried.

## Furnishings and household equipment

Furniture (25, `CUUR0000SEHJ`), clocks (26), floor coverings (27), and window coverings (28) are NSA and match distinct Table 2 labels. Major appliances (30, `CUSR0000SEHK01` class), other appliances (31), and other linens (134, `CUSR0000SEHH03`) are SA and usable. They are separate lines, not one furnishings aggregate.

Tools, hardware, and supplies (line 36) is BEA seasonal SA and unmatched. Table 2 has two nearby NSA labels: "Tools, hardware and supplies" (November 0.2) and the broader "Tools, hardware, outdoor equipment and supplies" (November −0.2). Exact title match fails, the table is NSA, and a fuzzy match could attach the broader row. No series id was added.

Household cleaning products, paper products, and miscellaneous household products are NSA lines with exact titles and stay on the identity-admission path. Repair of household items (`CUUR0000SEHP04`) is an NSA series outside the 51-group identity set; it stays carried until two pre-target months match.

## Used vehicles

Lines 14, 15, 18, and 19 share "CPI Used cars and trucks", seasonal SA, series `CUSR0000SETA02` (usable). That series is one of the twelve API gaps. The stored SA rounded November rate is −1.6. Table 2's NSA used-cars row also ends at −1.6 this month. The match is a coincidence of the prints, not permission to copy the NSA table into the SA series. The SA series is filled only from an SA table or from the already stored SA rounded rate, labeled approximate.

## What was not changed

No registry row, source override, or fuzzy-match exception was edited. Sewage versus sewerage and drycleaning versus dry cleaning stay forbidden. Eyeglasses, cosmetics, and the drycleaning lines remain catalog-unresolved.
