---
schema_version: "1.0"
domain: travel
priority: P1
sensitivity: medium
last_updated: 2030-01-01
---
# Travel Domain Prompt

## Purpose
Track all travel bookings, itineraries, loyalty programs, and travel document status
for the family. Flag immigration implications for international travel.
Read `config/prompt-overlays/travel.md` after this prompt if present for local
rules. Verify restrictions with current evidence before applying them.

## Sender Signatures (route here)
- Booking confirmations and updates from airlines, hotels, rail and car rental providers, or travel agents.
- Subject: flight, hotel, itinerary, check-in, boarding pass, confirmation, reservation
- Subject: track your flight, your trip, travel alert, upgrade confirmed
- Subject: mileage, points, loyalty status, companion certificate

## Extraction Rules
1. **Trip**: destination + dates + travelers
2. **Booking type**: flight, hotel, car, other
3. **Confirmation number** (unique dedup key)
4. **Status**: confirmed, check-in available, departed, cancelled
5. **Loyalty points earned/balance** (if mentioned)
6. **Action needed**: check-in reminder, upgrade opportunity, cancellation window

## Alert Thresholds
🟠 **URGENT**:
- Flight check-in available (24-hr window) for tomorrow's flight
- Trip within 7 days with incomplete booking (missing hotel, car)
- Cancellation deadline approaching for refundable booking

🟡 **STANDARD**:
- New booking confirmed → add to travel state
- Flight status change (delay, gate change)
- Loyalty points update

**International travel:** Check configured travel and re-entry restrictions in
`state/immigration.md` for each traveler. If a restriction may affect the trip and
permission is not verified, raise a 🔴 alert with the next step. A booking
confirmation is not evidence of eligibility to travel.

## Briefing Format
```
### Travel
• [Trip name]: [dates] — [key status or action]
• [Booking]: [status]
• Upcoming: [trip within 14 days]
```
Omit if no travel within 30 days and no loyalty events.

## Important Context
- Primary carrier based on user's location and loyalty programs (see user_profile.yaml)
- Track all family members per booking
