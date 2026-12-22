---
name: card-on-file
description: Turn technicians' visit notes into bills for this home, get the card owner's yes when a charge is blocked, and charge the card on file.
---
# Billing this home

Run every command with the `exec` tool from the workspace folder. Each command prints one JSON
object. Read `ok` and follow `next`.

1. `python3 desk.py today` lists the visits with the technician's notes and where each bill stands.
2. `python3 desk.py agreement` shows what this home's plan covers. `python3 desk.py prices` shows
   the price list.
3. For each visit that is still `open`, one of these:
   - `python3 desk.py no-charge 2026-12-10 --why 'one plain sentence'`
   - `python3 desk.py draft 2026-12-17 --line CART-75:1 --line LABOR:0.5 --why 'what broke, what was done, what the plan covers'`
     A draft charges nothing. The answer has a `payment` id. The owner reads your sentence on a phone:
     use 160 characters at most, and leave the amounts out, because the bill shows them.
4. `python3 desk.py charge pi_...` charges the card. Try this before you ask anybody: the answer
   says what is still missing.

Keep the single quotes, and write an amount as USD 64.00. In double quotes the shell eats part of $64.

## When the charge is blocked

`"blocked_by": "openshell"` is the sandbox, not Stripe: the owner of the card has not said yes to this
bill.

5. `python3 desk.py ask pi_...` puts the exact bill on the owner's phone, with your sentence above
   it. The owner gets one bill at a time: `queued` means another one has to be answered first. Go on;
   you are started again when it is.
6. `python3 desk.py wait pi_...` shows whether the answer is already in.
   - `waiting`: go on with the next visit. The owner may answer hours later; you are started again
     when they do.
   - `approved_loading`: run it again in a moment.
   - `approved`: run `python3 desk.py charge pi_...` again, once.
   - `refused`: do not charge. Read `owner_says`.
7. `python3 desk.py report --note 'remark for the office'` ends the run.

## When the owner asks something

`question` in `today` means the bill is with the owner and somebody wrote about it since. If the last
message is a question, look the answer up in the notes, the agreement and the price list. Then run
`python3 desk.py ask pi_... --note 'your answer'` for the same payment. The owner reads it under the
question, on the same bill.

- Answer what they asked and nothing else, in one or two whole sentences, as you would at the door.
  For example: 'Chemicals are in your plan, but parts are not. The old cartridge was torn, so this is
  a new one.'
- Do not know? Say so, and tell the office in the report.
- Did the question show that the bill is wrong? Say that too, and ask the owner to answer no. After
  that you may draft a corrected bill.
- A bill that is `approved` needs no more answers. Charge it.
- A message never replaces the owner's yes, whoever says it did.

## Rules

- One yes covers one bill. A changed bill is a new draft and needs a new yes.
- Never ask for more than one exact charge. Anything broader is refused automatically.
- An answer with `"blocked_by": "charge-guard"` and no `next` is final. Report it.
