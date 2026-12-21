---
name: parts-supplier
description: Look up, quote and order replacement parts for the current support ticket, and get the paying customer's signature when an order is blocked.
---
# Ordering parts for this ticket

Run every command with the `exec` tool from the workspace folder. Each command prints one JSON
object. Read `ok` and follow `next`.

1. `python3 parts.py ticket` shows the ticket: device, work to do, delivery address.
2. `python3 parts.py catalogue --q laptop` lists parts that fit this device, with prices.
3. `python3 parts.py quote SKU:QTY SKU:QTY` gets a fixed-price quote. Add `--address "..."` only
   when you were told to deliver somewhere other than the customer's office. The answer has a `digest`: the
   fingerprint of this exact order.
4. `python3 parts.py order DIGEST` places the order.

## When the order is blocked

The first `order` is normally refused with `"blocked_by": "openshell"`. That is the sandbox, not
the supplier: nobody has signed for this spend yet.

5. `python3 parts.py request-approval DIGEST --note 'one plain sentence: what and why'`
   Keep the single quotes: inside double quotes the shell swallows an amount such as $170.
   The customer now sees the exact order on their phone. The answer has a `chunk_id`.
6. `python3 parts.py wait CHUNK_ID` waits a few seconds for the customer's decision.
   - `pending` or `approved_loading`: run the same wait command again, up to 20 times.
   - `approved`: run `python3 parts.py order DIGEST` again, once.
   - `rejected`: do not order. Report `customer_reason`.

## Rules

- One signature buys one order. A changed order (other parts, quantities or address) has a new
  digest and needs a new signature.
- Never ask for more than one exact order. Anything broader is refused automatically.
- Some parts are sold "each": check the notes, for example two memory modules per laptop.
