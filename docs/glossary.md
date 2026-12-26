# Glossary

```{glossary}
bidding zone
  The largest area within which electricity can be traded without capacity
  allocation, and the unit day-ahead prices are published for (e.g. `PT`,
  `FR`, `DE_LU`). See {py:data}`pyentsoe.AREAS`.

EIC code
  The 16-character Energy Identification Code of a zone, e.g.
  `10Y1001A1001A82H` for DE-LU. The API is queried with it; every method also
  accepts it in place of a zone name. See {py:class}`~pyentsoe.Area`.

day-ahead price
  The clearing price of the day-ahead auction for one delivery period, in
  EUR/MWh for most zones. Hourly, and 15-minute from late 2025.

curve type A03
  A series format in which a point is omitted when its value equals the
  previous one. The parser fills such gaps forward.

classification sequence
  The number of an auction result within a document. When several cover the
  same hours, only sequence 1 is kept.

contract type
  The `contract_MarketAgreement.type` of a series: `A01` for a day-ahead auction,
  `A07` for an intraday one. Series that name another type than `A01` are left out.

reason code 999
  The code of the API's answer when it has no matching data, and also when it
  refuses a request or has an outage; the text tells which. An empty year inside a
  long range is skipped, and for a wholly empty range
  {py:class}`~pyentsoe.NoMatchingDataError` is raised. Any other text raises
  {py:class}`~pyentsoe.EntsoeError`.

DE_SPLICED
  The German series joined across the 2018 bidding-zone split: DE-AT-LU before
  2018-10-01, DE-LU after. See
  {py:meth}`~pyentsoe.EntsoeClient.day_ahead_prices_spliced`.

tidy shape
  The long frame shared by the author's API wrappers: `date` (UTC, tz-naive),
  `area`, `value`, `unit`. Requested with `tidy=True`.
```
