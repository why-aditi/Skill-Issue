# False-Positive Guide: Benign Activity That Looks Like ATO

How to avoid stepping up or blocking real customers. The false-positive rate is measured as STEP_UP or BLOCK on benign accounts, divided by benign accounts with any case. Each unnecessary BLOCK locks a real person out, so check these patterns before escalating.

## Core principle: location alone is not takeover

New country, new ASN and roaming RTT describe where someone is, not who they are. Takeover shows up in what happens after the login: contact changes, password resets, new payees, test transactions and large transfers. If only location or network signals fired and behaviour matches the profile, the default is ALLOW.

## Benign travel: new country, normal behaviour

Pattern: a real user logs in from a new country (holiday, business trip), usually on their usual device and browser family, and then does ordinary things: checks balances and pays known payees in usual amounts.
Signals that fire: new country (0.20), new ASN (0.25), maybe unusual hour from the time-zone shift (0.10) and RTT that differs from home.
Signals that stay quiet: no failure burst, no headless or emulator UA, no new device, no contact change, no new payee, no amount over 3x the average.
Decision: ALLOW. STEP_UP only if a new payee or large transfer appears during the trip. Travel plus a first-ever large transfer to a new payee is ambiguous, so verify.

## Travel versus attacker: distinguishing checks

Compare the case against these points:
- Device: travellers usually bring their own device (known fingerprint, known UA family). Attackers present a new device or an automation UA.
- Failures: travellers rarely produce 3 or more failed logins in 10 minutes. Stuffing does.
- Network type: travellers use hotel, mobile-roaming or residential networks. Hosting and datacenter ASNs point to automation.
- Sequence: travellers do not change their phone number and then reset their password from abroad.
- Fingerprint: a match to a promoted attacker fingerprint overrides the travel explanation.

## VPNs and privacy relays

Pattern: a user turns on a consumer VPN and appears in another country or on a hosting ASN while using their usual device and browser.
Signals: new ASN, possibly new country, RTT inconsistent with the claimed country (0.10).
Benign indicators: known device fingerprint, known UA family, successful first-try login, normal activity.
Decision: ALLOW, or STEP_UP if a contact change or new payee follows. A VPN combined with a headless UA or a failure burst is not benign. Apply the credential-stuffing guidance.

## Shared household devices

Pattern: family members use one tablet or laptop for separate accounts.
Signals: device shared with other users can fire (0.35).
Benign indicators: 2 accounts rather than 3-5, the device has a long history on each account, same home ASN and country, no new payees, usual hours.
Decision: ALLOW if nothing else fires. A device that is new to all linked accounts, on a foreign network, with money movement, is a fraud ring, not a household. See the fraud-ring guide.

## New phone or new laptop

Pattern: a user replaces their device. The fingerprint is new (0.30) and the UA family may change (0.15), but country, ASN and hour match the profile.
Benign indicators: login succeeds first try, no contact changes, ordinary spending.
Caution: this looks the same as the start of a low-and-slow takeover. The difference shows up later. A small test transaction within 1 hour, or a large transfer to a new payee within the next day or two, means STEP_UP. Ordinary activity means ALLOW.

## Genuine lost phone and support contacts

Pattern: a real customer loses their phone and contacts support.
Benign indicators: no risky login in the preceding 24 h, caller details match the profile, no urgency pressure, no transfer right after the change.
Decision: ALLOW the support request, or STEP_UP through a factor on file before the change if anything mismatches. Never verify using the new phone number being requested. A reset followed by a transfer from a new country is the SIM-swap pattern, not a lost phone.

## Typos and forgotten passwords

Pattern: 1-3 failed logins, then success, from the usual device and network.
Decision: ALLOW. Failed attempts matter when there are 3 or more in 10 minutes combined with a new ASN, new UA family or automation UA.

## One large but explainable payment

Pattern: an amount over 3x the user's average (0.30) to a payee already in the user's history, from a known device and network.
Decision: ALLOW. The same amount to a new payee, from a new device or after a contact change, is the takeover pattern, so STEP_UP.

## Before choosing BLOCK, check

1. Is there a promoted attacker fingerprint at the High band, or money movement after multiple strong signals? If not, BLOCK is not justified. Use STEP_UP.
2. Can every fired signal be explained by travel, VPN, a new device or a shared household?
3. Did anything happen after the login that a real user would not do?
If the answers are no, yes and no, ALLOW. If unsure, STEP_UP is the safe middle ground.
