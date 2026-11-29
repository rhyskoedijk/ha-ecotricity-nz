# Security

This page explains how the integration handles your Ecotricity customer portal login, and what it sends outside Home Assistant.

## Your Ecotricity portal account number and password

The Ecotricity portal login is optional. Without it, the integration never interacts with the portal.

**Where they're stored.** When you enter your account number and password during setup, Home Assistant saves them in the integration's config entry, in `.storage/core.config_entries` inside your Home Assistant configuration folder. This is how every Home Assistant integration stores credentials. Home Assistant doesn't encrypt that file, so it relies on the protection of the machine Home Assistant runs on and of its backups.

**Where they're sent.** Only to Ecotricity's customer portal, `https://portal.ecotricity.co.nz`, as the login form in the request that signs in (`custom_components/ecotricity_nz/api/portal.py`, `_async_login`). It's the same request your browser makes when you log in yourself, and it always uses HTTPS.

**What happens after login.** The portal gives the integration a session cookie, which is kept in memory only, in a connection used for nothing but the portal. The password isn't sent again until that session expires and the integration has to log in again.

## What's sent outside Home Assistant

The integration talks to two Ecotricity websites and nothing else. It has no analytics, telemetry or third-party services. The bill card is served by Home Assistant itself and only talks to Home Assistant.

| Destination                                                    | When                             | What's sent                                                                                                                                                                                                                                               |
| -------------------------------------------------------------- | -------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `onboarding.ecotricity.co.nz` (public sign-up site)            | At setup, then about weekly      | Your ICP number, plus the network code, price category and meter register codes that this same site returns for your ICP. Requests for public plan, plan name and chart files. A browser-check answer the site requires (see [api.md](api.md)). |
| `portal.ecotricity.co.nz` (customer portal), only with a login | At setup, then at least daily    | Your account number and password when logging in, then the session cookie. Date ranges for the usage data being imported.                                                                                                                                 |

With both, the integration identifies itself with a User-Agent of `HomeAssistant/<version> ecotricity_nz/<version>`, so Ecotricity can see the requests that come from this integration and which Home Assistant version is running. During setup, reauthentication and reconfiguration, the User-Agent is `HomeAssistant ecotricity_nz config flow` instead.

The **Current time-of-use chart** image is the one exception. It points at the chart on `onboarding.ecotricity.co.nz`, and Home Assistant's image component downloads it when the image is shown, and again whenever the chart changes (a new season, a switch between weekday and weekend, or a restart). Those requests carry only the public chart's path, with Home Assistant's own User-Agent, `HomeAssistant/<version> httpx/<version> Python/<version>`.

## What stays visible inside Home Assistant

- Entity IDs include your ICP number (for example `sensor.icp_0000123456ab1c2_current_import_price`), and so does the device name. Keep that in mind when sharing screenshots, dashboards, automations or logs.
- Sensors and their attributes include your network, price category, plan and meter details, including the meter's serial number, but not your address.
- The pricing fetched from Ecotricity is saved in `.storage/ecotricity_nz.<entry_id>.pricing`, so it keeps working offline. It includes your ICP number and meter serial numbers, because sensors show them, but not your address or region, which no sensor uses, so they aren't read from Ecotricity's response at all. It holds no credentials. It's deleted when you delete the entry, and it's included in Home Assistant backups like the rest of `.storage`.
- Where each part's cost statistics start for your chosen plan is saved in `.storage/ecotricity_nz.<entry_id>.costs`: statistic names and an hour, nothing personal. It's deleted with the entry too.
- When the portal took in your meter data over the last 30 days, and the few minutes' offset the integration adds to its checks, are saved in `.storage/ecotricity_nz.<entry_id>.import_schedule`, to learn when to check for new usage. It holds times only, nothing personal, and is deleted with the entry.
- While setup is waiting to fetch pricing again after a failure, the ICP number, the chosen plan's ID, how many fetches failed and when are saved in `.storage/ecotricity_nz.<entry_id>.backoff`. It's deleted once a fetch works, and with the entry.
- The bill card's websocket commands (`ecotricity_nz/bill`, `ecotricity_nz/bill_days`, which counts the days of daily charges in a range, and `ecotricity_nz/icps`, which lists the ICPs set up and their entries' titles for the card's editor) are open to any signed-in Home Assistant user, like the statistics it points to. `ecotricity_nz/bill` returns your ICP number, network name, line loss factor, your plan's rate descriptions and the statistic IDs, but no credentials, meter serials or address.
- Debug logs name the portal request and status when one fails, but never include the page the portal sent back, which can show your account details.
- Usage and cost statistics are named with your ICP number and show what you used and spent each hour. They stay in Home Assistant's history, and its backups, until you remove them under **Developer tools > Statistics**, even after the entry is deleted.

## Reporting a vulnerability

Please don't report security problems in a public issue. Use **Report a vulnerability** on the repository's Security tab to send a private report, and include what's affected and how to reproduce it.
