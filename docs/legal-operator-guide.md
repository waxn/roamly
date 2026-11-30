# Running Roamly for other people: an operator's guide

_This is practical guidance, not legal advice. If anyone other than you will
keep personal data on your instance, have a lawyer in your jurisdiction review
your terms and privacy policy._

If you run Roamly only for yourself, you can stop reading. The moment someone
else has an account, **you** are the operator: you decide who can see their
location history, and you are the one responsible for it. The Roamly authors
hold no data from your instance and are not a party to your users' terms.

## What the software gives you

Every instance serves `/terms/`, `/privacy/` and `/notices/`.

| Edition | Switch | What it says |
|---|---|---|
| Self-hosted (default) | `ROAMLY_HOSTED` unset or `false` | Describes what the software does with data, names you as operator, and tells users to ask you for anything beyond that. Makes no promise about encryption, backups or retention beyond what the software does. |
| Hosted service | `ROAMLY_HOSTED=true` | A full service agreement and privacy policy written for a public, free, individually-run service: 18+ only, no warranty, liability cap, not-encrypted-at-rest disclosure, Cloudflare disclosure, governing law. Also adds a required "18+ and I agree" checkbox to signup. |

Do not turn on the hosted edition unless you actually run a public service and
the statements in it are true of your setup. Read both pages and edit
`tracker/templates/tracker/legal/` where your facts differ (see the checklist
below), because a policy that overstates your security is worse than none.

## Setup checklist

1. **Set who you are.** `LEGAL_OPERATOR_NAME` (a person or company) and, for the
   hosted edition, `LEGAL_GOVERNING_LAW` (for example `Maine, USA`). Unset, the
   pages say "the operator" and "the jurisdiction where the operator resides".
2. **Set a contact address.** Admin Panel → Contact. The pages show it as the
   place to send privacy requests, copyright notices and abuse reports. Without
   it they point to the home-page contact link.
3. **Set log retention.** Admin Panel → Retention. The access log holds IP
   addresses and defaults to 30 days; the event log (logins, failures,
   deletions, with IP and username) defaults to **forever**. The privacy page
   reads these numbers, so it will tell users the truth, but keeping IPs
   forever is rarely something you want to have to explain. A year or less for
   the event log is typical.
4. **Check what sits in front of the app.** A reverse proxy, tunnel or CDN
   (Cloudflare, for example) can read all traffic. The hosted page names
   Cloudflare. If you use something else, edit the page.
5. **Check your encryption claims.** The software does not encrypt the database
   or uploaded files at rest. The hosted page says so. If you encrypt the disk,
   say how, but don't claim end-to-end encryption: there is none.
6. **Know what you add.** Custom JS (Admin Panel) can load analytics; the pages
   detect it and warn visitors, but you must describe it. Turnstile, push
   (Firebase), SMTP, S3 backups, AI providers, flight keys and map keys each
   send data to a third party; the pages list the generic cases.
7. **Backups.** If you back up the whole server, deleted data persists in those
   backups until they rotate. The pages say that; keep the rotation short.
8. **Existing users.** If you switch to the hosted edition on a running
   instance, people already signed up never ticked the box. Tell them (email or
   a notice) that the terms changed, and consider asking for acceptance.
9. **Copyright notices (DMCA).** If strangers can post content (public trip
   blogs with comments), U.S. safe-harbor protection requires a designated
   agent registered with the Copyright Office (a small online filing). The
   hosted terms describe a notice process but do not claim a registered agent.
10. **AGPL.** If you modify Roamly and let others use it over a network, you
    must offer them the source of your modified version. A link to your fork in
    the footer is enough. The footer already links to the upstream repo; change it.
11. **Bump `LEGAL_VERSION`** in `roamly/settings.py` whenever you change the
    substance of the terms or policy. It is shown on the pages and recorded at
    signup.

## Things the pages cannot do for you

- **Children.** The hosted edition is 18+. If you allow minors, you need
  parental consent flows and, in the US, COPPA compliance for under-13s; in the
  EU, the age of digital consent varies from 13 to 16. Family Circle is the
  feature most likely to involve children's location.
- **Other people's location.** Tracking someone who does not know is unlawful in
  many places. The terms forbid it and the software makes sharing opt-in, but
  you are the first person a victim or a court will contact.
- **GDPR / UK GDPR.** If you have users in the EU or UK you need a lawful basis
  for each use, a records-of-processing list, data-processing terms with your
  processors, and a way to answer access and erasure requests within a month.
  Transfers out of the EU need a mechanism; a hobby operator often cannot offer
  one, which the hosted page says plainly.
- **U.S. state privacy and health-data laws.** Several states regulate precise
  geolocation, and a few (Washington, Nevada, Connecticut) regulate "consumer
  health data" with no size threshold. Roamly's health sync is opt-in and off by
  default, but check whether a law applies to you.
- **Breach notification.** Most places require you to tell affected users, and
  sometimes a regulator, after a breach. Know the rules where your users live.
- **Taxes, payments, accessibility, advertising rules.** Not covered. Roamly
  takes no payments.
