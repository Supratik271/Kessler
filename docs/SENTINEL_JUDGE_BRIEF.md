# Kessler Sentinel in one minute

Sentinel looks for predicted close approaches involving up to five selected satellites. A backend worker keeps scanning while the dashboard is closed, as long as the backend is running and the computer is awake. It reuses cached CelesTrak orbital elements, validates targeted imports and screens each monitored satellite against the selected catalog.

SGP4 predicts the objects' motion. A fast screening step finds possible close approaches, then numerical refinement estimates when each pair comes closest, its separation and relative speed. The risk score combines distance, urgency and relative speed. It is a prioritization heuristic. A score of 52 does not mean a 52% chance of impact.

Sentinel records warnings in the dashboard and can send qualifying alerts to an authorized Telegram chat. A separate delivery worker limits retries and suppresses repeats. Orbital calculations work without an AI model.

The demonstration uses a bounded catalog and public orbital estimates. Maneuvers, aging data and missing objects can change or invalidate a prediction. A completed scan only describes the objects, horizon and threshold examined. Operational decisions require authoritative tracking and operator review.
