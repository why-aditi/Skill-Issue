# Step-Up Policy: Choosing ALLOW, STEP_UP or BLOCK

Decision policy for the Case Analyst. There are exactly three actions: ALLOW, STEP_UP and BLOCK. A case opens when account risk reaches 0.6 or more, where account risk = 1 - product of (1 - final_i) over the account's signals in the last 24 hours. A signal's final score = min(1, base + boost).

## What each action means

- ALLOW: no intervention. The activity goes ahead. Use it only when the evidence is explained by benign behaviour and no money movement or contact change is suspicious.
- STEP_UP: extra verification is required before the session or action continues, for example a one-time code sent to a factor on file before the risky activity, or an in-app confirmation on a trusted device. A real user passes it in seconds. An attacker without the second factor is stopped. STEP_UP counts as caught if it comes before the takeover point.
- BLOCK: the session is ended, pending payees and transfers are held, and the account is locked until recovery through a verified channel. BLOCK is costly for a real user, so it needs strong grounds.

## Default rule: prefer STEP_UP when unsure

When the evidence is mixed, incomplete or conflicting, choose STEP_UP. It stops attackers at low cost to real users. Never default to ALLOW because evidence is missing. If the decision cannot be made reliably (for example invalid output after a retry), the system defaults to STEP_UP and flags llm_error. Uncertainty never resolves to ALLOW.

## When BLOCK is justified

BLOCK only when at least one of these holds:
1. A promoted (confirmed) attacker fingerprint from si-patterns matches the account's activity at the High band (match quality 0.75 or above). Cite the fingerprint id.
2. Money movement (new payee, test transaction, transfer over 3x the user's average) follows multiple strong signals from independent agents, e.g. new ASN + headless UA + failure burst on login, then a new payee.
3. A transaction follows a password or phone change that itself followed a risky login or a support request with mismatched caller details.

A draft fingerprint that has not been promoted is not grounds for BLOCK on its own. Treat it as supporting evidence for STEP_UP.

## When STEP_UP is the right call

STEP_UP when any of these holds and BLOCK criteria are not met:
- First successful login after 3 or more failed attempts in 10 minutes, from a new ASN or new UA family.
- A fingerprint matches at the Mid band (0.50-0.75).
- Phone number or email change requested within 24 h of a risky login, or with urgency language or mismatched caller details.
- A new device followed by a small test transaction (under 2) within 1 hour.
- A first large transfer or new payee from a device first seen in the last 48 h.
- The device is shared with 2 or more other users today, but no money has moved yet.

## When ALLOW is acceptable

ALLOW only when all of these hold:
- No promoted fingerprint matches at Mid or High band.
- No contact-detail change, password reset or new payee in the window, or any such change was made from a long-established device.
- The risk comes from location or network signals alone (new country, new ASN, roaming RTT) and behaviour after login matches the profile: usual amounts, known payees, usual device or a known UA family.
See the false-positive guide for benign patterns that fit this description.

## Escalation within one account

Decisions are per case, but an account can escalate:
- After STEP_UP, if the next event is a new payee or transfer from the same infrastructure, the next case should BLOCK.
- After ALLOW, a later contact change or large transfer opens a new case with fresh evidence. Do not carry the earlier ALLOW forward as proof of innocence.
- A promoted (confirmed) attacker fingerprint matching at the High band justifies BLOCK at the first event from that infrastructure, before any money moves. Do not wait for the payee add: an account gets one case per 24 hours, so a STEP_UP now means no second case when the payee is added. A fingerprint at the Mid band, or a draft at any band, is STEP_UP.

## Timing: act at the earliest safe point

Lead time (events between the first STEP_UP/BLOCK and the takeover point) is a headline metric. Act at the earliest event where the policy above is satisfied:
- Credential stuffing: at the first successful login, not at the transfer.
- SIM-swap style: at the phone number change, before the password reset.
- Low-and-slow: at the test transaction or the first new payee, before the large transfer.
- Fraud ring: at the second or third account seen on the shared device or /24.

## Writing the decision

- why_plain: at most 3 sentences a non-engineer can follow, e.g. "Stepped up: 6 failed logins then a success from a network this user has never used, using an automated browser."
- evidence_ids: cite signal, event, fingerprint and playbook passage ids. Do not cite evidence you were not given.
- what_would_change_my_mind: name the concrete fact, e.g. "the user passes the step-up from their usual phone" or "the payee is already in the user's history".
- confidence: below 0.6 should normally pair with STEP_UP, not BLOCK.
