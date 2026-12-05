# Family Powder

Snow forecasts, pass coverage, ticket cost, parking and drive times for 20 Colorado ski areas and 24 in Utah, Wyoming, California, Oregon, New Mexico, Arizona and Nevada. Alerts are Colorado only. Powder alerts cover the 12 where the kids and at least one parent have pass access.

## Setup (about 15 minutes, on a computer)

1. **Create a GitHub repository.** A free account needs it to be public. The app uses "Dad / Mom / Kids" only, with no names.
2. **Upload everything in this folder**, keeping the folder structure. The `.github` folder is hidden on a Mac: press Cmd+Shift+. in Finder to see it.
3. **Settings → Pages → Source: GitHub Actions.**
4. **Install the free ntfy app** (iPhone or Android) on each phone. Subscribe to a topic name nobody could guess, such as `powder-` followed by 12 random characters. Anyone who knows the name can read or post to it.
5. **Settings → Secrets and variables → Actions → New repository secret:** name `NTFY_TOPIC`, value = that topic name.
6. **Actions tab → powder → Run workflow**, tick "Send a test notification".
7. Open `https://YOUR-USERNAME.github.io/REPO-NAME/` on your phone, then Share → Add to Home Screen.

## Alerts

- Runs about 5:17 a.m. and 6:07 p.m. Mountain time (an hour later during daylight time). GitHub can run late.
- Alerts when the middle forecast reaches 5" or more. The morning run also alerts on a 5" sensor rise.
- To change the threshold for alerts, add an Actions *variable* named `POWDER_INCHES`. The box in the app changes only what you see on that phone.
- GitHub pauses scheduled runs in a public repository after 60 days with no repository activity. It emails you first; re-enable it in the Actions tab.

## What the numbers are

- **Day total:** snow in the 24 hours ending 6 a.m.
- **Forecast:** median of NOAA/NWS, GFS, ECMWF, GEM and ICON. NOAA reaches about 3 days.
- **Sensor:** change in snow depth at a nearby SNOTEL gauge. Settling and wind can make it differ a lot from the resort's report. Snowmass and Sunlight have no close gauge assigned.
- **OpenSnow:** linked, not included. Its API is offered to select partners only.
- **Resort-reported totals:** linked, not included.

## Check these

- Pass rules were read on Dec 3, 2026 and are in the `config` block of `site/index.html`. Edit them there.
- Ikon Base at A-Basin, Copper, Winter Park and Eldora is treated as having no blackouts, per ZRankings. Confirm on ikonpass.com.
- Snowmass blackout dates are assumed to match the standard Ikon Base dates.
- The app does not count days you have already used (3 for Dad's partner days, 5 for Mom at Steamboat and Snowmass, 4 for the kids).
- Drive times are rough estimates from Boulder. Ticket prices are mostly peak, undiscounted figures from a Denver Gazette list (Nov 11, 2026).
- Do not add your kids' passport link to this folder: the repository is public.
- Resort coordinates are approximate. OpenSnow links were not each tested.
