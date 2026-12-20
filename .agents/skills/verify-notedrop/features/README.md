# notedrop Verification Feature Map

User-POV empirical journeys verified by
[../scripts/verify_notedrop.py](../scripts/verify_notedrop.py) against isolated
temporary `NOTEDROP_HOME` and `NOTEDROP_STATE_HOME` directories.

| Feature | Summary | Doc |
| --- | --- | --- |
| Delivery | Two independent CLI processes send, receive via `wait`, and inspect via `show` and `inbox` through real filesystem files without acknowledging | [delivery.md](delivery.md) |
| Idempotency | Identical `--key` retries produce one logical delivery and unchanged disk state; conflicting reuse exits `2` | [idempotency.md](idempotency.md) |
| Acknowledgement | `ack` updates only the intended recipient's local receipt and unread state while keeping peer recipients isolated and `NOTEDROP_HOME` free of receipts | [acknowledgement.md](acknowledgement.md) |
| Recovery | Fresh restarted CLI processes (`inbox`, `inbox --all`, `status`, `brief`, `doctor`) preserve exact unread and acknowledged state across restarts, followed by clean teardown | [recovery.md](recovery.md) |
