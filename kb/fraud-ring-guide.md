# Fraud-Ring Guide: Linked Accounts and Shared Infrastructure

How to recognise and respond to fraud rings and mule networks, where one operator controls several accounts from shared infrastructure, and to attackers who return against new victims.

## What a fraud ring looks like in the event stream

One device fingerprint and one IP /24 prefix show up across 3-5 unrelated accounts within one simulated day. Each victim sees a login from a new country, a new ASN and a never-seen device. Transfers often follow, sometimes to the same new payee across accounts. No single account looks dramatic. The ring is only visible when the accounts are linked.

## The defining ring signal: device shared across users

The Device Agent scores "device shared with 2 or more other users today" at 0.35, its strongest feature alongside emulator/headless UA. A real person rarely logs in to 3 unrelated accounts from one device in one day. When this signal is present, treat the device fingerprint as shared infrastructure, not as the user's own device, even if it is a common phone model and browser.

## Linking accounts: which infrastructure keys matter

Link accounts in order of strength:
1. Device fingerprint (device_fp): strongest. Identical fingerprints across unrelated users are rarely coincidence.
2. IP /24 prefix plus ASN: strong when the ASN is a hosting network or is foreign to all of the linked users.
3. User-agent family plus hour of day: weak alone, but supports the link when combined with 1 or 2.
4. Shared new payee across accounts: strong evidence of a mule account that collects the funds.
Do not link accounts on country alone. Many users share a home country and many travellers share a destination.

## Household and shared-device exceptions

A shared device is not always a ring. Two accounts in the same family on one tablet are normal. The difference:
- Household: 2 accounts, a long shared history on the device, same home country and home ASN, no new payees.
- Ring: 3 or more accounts, the device is new to every one of them, a foreign or hosting network, and money movement.
Before treating a shared device as a ring, check that it is new to the accounts. See the false-positive guide.

## Response for the first account in a ring

The first account seen on the infrastructure has no link evidence yet. Decide it on its own signals using the step-up policy. If money moves after a new-country, new-device login, STEP_UP. Record the device fingerprint and /24 in the reasoning so later cases can link to it.

## Response once the ring is visible

When a case shows the device-shared signal or the same /24 as another account under investigation today:
- No money moved yet: STEP_UP the account.
- New payee or transfer from the shared device: BLOCK, because money movement follows multiple strong signals.
- A promoted ring fingerprint matches at the High band (0.75 or above): BLOCK at the first login from that infrastructure.
List the linked account cases or signal ids in evidence_ids so the explain view can show the link.

## Returning attackers: the collective-memory case

Confirmed attackers reuse infrastructure on new victims days later: the same ASN, IP /24 prefix, UA family, device fingerprint and timing habits. Promoted attacker fingerprints in si-patterns capture this. When a fingerprint matches:
- High band (0.75 or above): the signal agents add a boost of 0.35 x match quality. Treat it as a confirmed attacker. If the fingerprint is promoted, BLOCK at the first probe; do not wait for a contact change, payee add or transfer, because the account gets no second case within 24 hours. A draft at the High band is STEP_UP.
- Mid band (0.50-0.75): boost 0.15 x match quality. STEP_UP and cite the fingerprint as supporting evidence.
- Below 0.50: no boost. Do not rely on the match.
The goal is to stop the returning attacker at the first probe, before any takeover, instead of waiting for the old sequence to replay.

## What makes a fingerprint trustworthy

Only promoted fingerprints count as confirmed knowledge. A fingerprint is promoted only if it cites confirmed cases on at least 2 different accounts, or 1 confirmed case plus a known attack IP flag. This rule exists so that one false positive cannot poison every agent. Draft or unpromoted fingerprints are hints, never grounds for BLOCK on their own.

## Partial matches and drift

Attackers change one or two attributes between campaigns, for example a new IP within the same ASN, or an updated browser version within the same UA family. A match on device fingerprint plus /24 with a changed UA version is still strong. A match on UA family alone is weak. When infrastructure matches but behaviour differs (no failure burst, different hour), lean STEP_UP rather than BLOCK and note the difference in what_would_change_my_mind.

## Writing up a ring case

- why_plain example: "Blocked: this phone was used to log in to 3 other accounts today from the same foreign network, and a transfer to a new payee followed."
- Name the shared keys (device fingerprint, /24, ASN) and the number of linked accounts.
- If the case is later confirmed, the Librarian drafts or updates a fingerprint from it. Clear infrastructure keys in the reasoning make that easier.
