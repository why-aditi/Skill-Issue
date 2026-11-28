# ATO Typology: Account-Takeover Attack Patterns

Reference for the Case Analyst. Each section describes one account-takeover (ATO) pattern: the order of events, the signals that fire, where the takeover point is, and the earliest safe point to intervene. The takeover point is the first event where money moves or the attacker gains control of the credentials. A case is caught before takeover only if STEP_UP or BLOCK comes before that event.

## Credential stuffing: sequence and signals

Credential stuffing replays leaked username/password pairs against many accounts with automation.

Typical sequence: several failed logins in a few minutes, then a successful login, then a new payee is added, then a transfer to that payee.

Signals that fire:
- Login from an ASN the user has never used, often a hosting or datacenter network rather than a home or mobile ISP (new ASN, weight 0.25).
- Country differs from the user's home country (new country, 0.20).
- Automation user agent such as HeadlessChrome or a scripting library like python-requests (new UA family 0.15; emulator/headless 0.35 on the Device Agent).
- 3 or more failed attempts in the last 10 minutes (0.20). Confirmed stuffing usually shows 4-8 failures in under 5 minutes before the success.
- Known attack IP flag (0.20).
- Login at an unusual hour for the user, e.g. 02:00 (0.10).

Behaviour after success: a payee add within about 20 minutes and a transfer within about 30 minutes of the payee add (transfer-after-payee-add 0.25).

## Credential stuffing: when to act

- Takeover point: the first transfer.
- Earliest safe intervention: the first successful login after the failure burst. STEP_UP there blocks the attacker, who does not have the second factor, and costs a real user very little.
- Escalate to BLOCK when a new payee is added from the same session or infrastructure, or when a promoted attacker fingerprint matches at the High band (0.75 or above).
- A failure burst with no success is not a takeover yet. Record the signal and do not act on the account unless other signals are present.

## SIM-swap style takeover: sequence and signals

The attacker uses the support channel to move the victim's phone number or contact details to their control, then resets the password.

Typical sequence: support contact claiming "lost my phone", then a phone number change request, then a password reset, then a login from a new country, then a transfer.

Signals that fire:
- Contact-detail change on the support channel (0.30).
- Urgency language in the ticket ("urgent", "locked out", "travelling, need access now") (0.15).
- Caller details that do not match the profile (0.25).
- Support request within 24 h of a risky login (0.30).
- Login from a new country, new ASN and new device after the reset.
- First transaction after a password or phone change (0.30).

## SIM-swap style takeover: when to act

- Takeover point: the password reset. That is when the attacker gains the credentials. A later transfer is the loss, but the account is already lost at the reset.
- Earliest safe intervention: the phone number change request. STEP_UP there means verifying through a channel that was on file before the change, never the new number.
- BLOCK when a transaction follows a password or phone change and comes from a new country or device, or when a promoted fingerprint matches.
- The account's own pre-change devices and contact details count as trusted evidence. Anything enrolled after the change does not.

## Low-and-slow takeover: sequence and signals

A patient attacker who already has working credentials and tries to look like the real user.

Typical sequence: a login from a new device at the user's usual hour, then a small "test" transaction, then about a day of waiting, then a large transfer.

Signals that fire:
- Device never seen before (0.30). This is often the only strong login signal.
- Country and hour usually match the user's profile, and RTT is consistent with the home country. These signals stay quiet.
- Small test amount (under 2) within 1 h of a risky login (0.30).
- Later, a transfer over 3x the user's average (0.30), often to a new payee (0.25).

## Low-and-slow takeover: when to act

- Takeover point: the large transfer.
- Individual scores are moderate, so the account-risk combination matters. Account risk = 1 - product of (1 - final_i) over the last 24 h. A new device (0.30) plus a test transaction (0.30) plus a new payee (0.25) gives about 0.63, which crosses the 0.6 case threshold.
- STEP_UP on the first large transfer or new payee from a device first seen within the last 48 h.
- Do not dismiss a small test transaction because the amount is trivial. It usually means the attacker is checking that the account works.

## Fraud ring / mule network: sequence and signals

One operator controls many accounts, either taken over or mule accounts, from shared infrastructure.

Typical sequence: the same IP range (/24) and the same device fingerprint log in to 3-5 different accounts within one day, often followed by transfers.

Signals that fire:
- Device shared with 2 or more other users today (0.35), the defining ring signal.
- Same /24 prefix across unrelated accounts.
- New country, new ASN and new device for each individual victim.

See the fraud-ring guide for linking and response.

## Decoy: benign travel that looks like ATO

A real user logs in from a new country and then behaves normally: familiar spending, no contact changes, no new payees. Country and ASN signals fire, but nothing else does. See the false-positive guide. The correct action is usually ALLOW, or STEP_UP only if money movement looks unusual.

## Returning attackers: reused infrastructure

Confirmed attackers come back days later against new victims and reuse their infrastructure: the same ASN, IP /24 prefix, user-agent family, device fingerprint and timing habits (the same hour of day). A match against a promoted attacker fingerprint in si-patterns is the strongest single piece of evidence available. When one matches at the High band, act at the first probe (first successful login or first contact change) instead of waiting for the full sequence to repeat.
