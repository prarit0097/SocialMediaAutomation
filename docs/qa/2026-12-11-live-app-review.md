# Live app review, 11 Dec 2026

Walked through postzyo.com after the control panel deploy, signed in with the owner's first Google account
(Chrome, existing Google session). The panel itself was also checked locally page by page in light and dark,
desktop and mobile.

## Problems found and what was done

| # | Area | Problem | Status |
|---|------|---------|--------|
| 1 | Control panel sign-in | Live Google sign-in was refused with "Access denied" (`stale_google_login`): Google returned the owner's older sign-in time even though the panel asked for a recent one (`max_age`), so the freshness check failed for a signed-in owner. | Fixed: the freshness check is now off by default (`CONTROL_GOOGLE_MAX_AGE=0`); the Authenticator code is the fresh factor. |
| 2 | Profile page | Owner with lifetime access was shown as "Expired" with an old expiry date. | Fixed: profile and other plan displays show full access. |
| 3 | Subscription page | Full-access users still saw "Choose the right plan" sales copy above their "Lifetime access" status. | Fixed: heading and intro adapt to full access. |
| 4 | Planning | Calendar items could not be deleted (no API or button). | Fixed: delete endpoint and button added. |
| 5 | Subscription | Users with a free grant cannot buy a paid plan while the grant runs (plan cards hidden). | Left as is: product choice; noted for the owner. |

## Checked and working on the live site

- Google login for the app, logout, owner lifetime access past the paywall.
- Dashboard home, Accounts, Overview, Scheduler, Planning (create item, open in scheduler), Insights, AI Insights,
  Profile, Subscription, Help.
- Public pages: home, pricing, help, blog index and guide, privacy, terms, data deletion, sitemap.
- `/admin/` returns 404; panel sign-in page loads with no-store, frame-deny and CSP headers; no console errors.

## Not tested live, and why

- Connecting Facebook/Instagram, publishing, insights refresh and AI analysis on real data: the first owner account
  has no connected Meta pages, and connecting them means granting OAuth access to the owner's Facebook, which was not
  done without the owner present. These flows are covered by the automated tests.
- Payments: no real Razorpay payment was made.
- Panel authenticator enrollment on production: it must be done with the owner's own phone.
