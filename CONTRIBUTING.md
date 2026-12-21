# Contributing to StockVault

Thank you for helping businesses account for every unit.

## Ground rules

- Money is always integer cents. Never use floating point for money.
- Every tenant record query must include the organisation id.
- Stock changes must go through the movement ledger. Never edit a balance directly.
- Reservations must respect available stock and expiry order.
- Add or update tests for every behaviour change.
- Keep visible copy free of hyphen and dash characters.
- Keep the interface light only.

## Local check

```bash
python3 -m unittest discover -s tests -v
```

## Good first issue ideas

- Add an invented CSV fixture for a common supplier export shape.
- Improve an accessibility label in the dashboard.
- Add a report test with invented data.
- Document one API flow with a worked example using invented data.

Never commit real customer, patient, supplier or payment data.
