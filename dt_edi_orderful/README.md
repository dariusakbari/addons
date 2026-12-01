# Orderful EDI

Odoo 19 connector for a grocery direct-store-delivery (DSD) flow over [Orderful](https://www.orderful.com/). Documents use Orderful's standard X12 transaction JSON (`message.transactionSets`), the shape on Orderful's 850, 855, 856 and 810 reference pages. The legacy OrderfulJSON dialect (keys such as `purchaseOrderNumber_03`) is not accepted.

Loblaw's implementation guide is not in this module. Every choice that guide is likely to make is a field on the trading partner, or a method marked `TODO`.

## What it installs

| Model | Purpose |
| --- | --- |
| `dt.edi.partner` | One customer company: Orderful ISA id, enabled documents, identifier order, ship-to rule, 855 / 856 / 810 options |
| `dt.edi.buyer.code` | Buyer article number for one product and one customer |
| `dt.edi.message` | Inbound and outbound EDI document, raw JSON, status, Orderful id, chatter |
| `res.partner.dt_edi_gln` | EDI GLN, labeled so it does not clash with Accounting's GLN. That field is also accepted when it is installed |
| `res.partner.dt_edi_store_number` | Store number used when ship-to matching is the store number |
| `sale.order` / `sale.order.line` | Requested dates, department, PO type, raw references, EDI line number |
| `product.template.dt_edi_gtin_indicator` | Indicator digit used to compute a case GTIN-14 from a UPC-A |

Case GTIN-14 is not a new product field. In Odoo 19 `product.packaging` was removed. A case is a unit of measure on the product (`product.template.uom_ids`), and the case barcode is `product.uom.barcode` for that unit.

Dependencies are Community modules only: `sale_management`, `sale_stock`, `stock`, `account`, `contacts`. The module does not depend on Enterprise or on `delivery`. Lot and best-before data are optional.

## Setup

1. Install **Orderful EDI**.
2. In Settings, as an administrator, open **Orderful EDI**.
   - **Test mode** is on. Leave it on until a person is ready to transmit. While it is on, Odoo never POSTs to Orderful. Outbound JSON is built and stored only. Fetching still does a GET when you ask it to. A retrieval confirmation (the poller approve call) is also withheld, because that call is a POST.
   - Set the base URL (`https://api.orderful.com` for the US network, or the EU host if that is the account).
   - Set the API key. It is stored in `ir.config_parameter` (`dt_edi_orderful.api_key`), shown with a password widget, and readable only by Settings administrators. EDI managers can send without being able to read the key back.
   - Set **Sender ID** to this company's ISA id.
   - Leave **Orderful stream** on Test. Turning Test mode off does not switch the stream to Live.
   - Set the inbound poller bucket id from the Orderful communication channel.
3. Create a **Case** unit of measure whose reference unit is Unit and whose quantity is the number of eaches in a case. Add that unit to each product's packagings. Put the UPC-A on the product barcode. On the product's EDI tab, **Set case GTIN-14 from UPC** writes the GS1 case code onto that packaging unit. The helper checks the UPC-A, then builds indicator + the leading zero that lifts a GTIN-12 to GTIN-14 + the first 11 UPC digits + a new mod-10 check digit. UPC `990497300014` with indicator `1` is `10990497300011`.
4. Create a trading partner on the customer company (not on a store).
   - Orderful partner ID = the buyer's ISA id.
   - Enable only the documents the guide allows. 850 starts enabled. 855, 856 and 810 start disabled.
   - Product identifier order defaults to buyer article, then case GTIN-14, then UPC. Qualifiers default to the X12 codes BP, UK and UP. Change them if the guide says otherwise.
   - Ship-to match defaults to store number with qualifier `92`. Put the store number on each delivery contact. GLN and the contact's reference are the other two choices.
   - The case is the product's own packaging unit (the barcode on that unit is the case GTIN-14). A buyer article can name a different case unit. The trading partner's case unit is only a fallback. The X12 case code stays `CA` until the guide says `CS`.
   - EDI timezone, for example `America/Toronto`. Empty uses the company contact's timezone, then the user's. Dates and times are not left in UTC.
   - Fractional case quantities on an 850 are rejected unless **Allow fractional cases** is turned on. Unit prices on the 855 and 810 use **Price decimals** (default 2).
5. Enter buyer article numbers under EDI → Configuration, or on the product.
6. The scheduled action **EDI Orderful: fetch inbound 850** is installed inactive. Use **Fetch now** while testing. Activate the schedule only after the bucket and the API key are set.

Sales users can read EDI messages. Only the **EDI Manager** group (and Settings administrators) can send, fetch, or rebuild. Sending is the **Send** button on the message. It is refused while Test mode is on, refused when that document is not enabled for the partner, and it does not call Orderful again once an Orderful transaction id is stored.

Automatic sending is a hook (`dt.edi.message._dt_edi_auto_send`) controlled by **Send outbound documents automatically**. It is off. Test mode still blocks the HTTP call.

## Data mapping

Dates and times are `CCYYMMDD` and `HHMM` in the trading partner's EDI timezone. Quantities and prices are in each product's own case. Inbound quantities must already be in the configured case code, and a fractional case is an error unless the partner allows it.

### 850 inbound → draft sales order

Fetched from `GET /v3/polling-buckets/{bucketId}`. Each transaction is stored before it is mapped. Nothing is confirmed automatically.

| JSON | Odoo |
| --- | --- |
| `sender.isaId` | Trading partner `orderful_isa_id` |
| `id` | `dt.edi.message.orderful_transaction_id` (a second copy is not imported) |
| BEG03 `purchaseOrderNumber` | `sale.order.client_order_ref`. A second open order with the same PO for this customer is rejected |
| BEG01 | Only `00` (original) is imported |
| BEG05 | `date_order` |
| BEG02 | `dt_edi_po_type_code` |
| DTM `002` | requested delivery date and `commitment_date` |
| DTM `010` | requested ship date. Used as the commitment date only when no delivery date was sent |
| REF with the department qualifier (default `DP`) | `dt_edi_department` |
| Other REF pairs | `dt_edi_reference_notes` |
| N1 `ST` | `partner_shipping_id`, matched by the partner's rule. No match, no order |
| PO1 quantity and price | quantity and price in the case unit resolved for that line (GTIN's unit, the buyer article's case, or the product's packaging). The price must match that case size |
| PO1 product ids | matched in the partner's identifier order |
| PO1 assigned id | `sale.order.line.dt_edi_line_number` |

Any unmatched product, store or price is listed on the EDI message and no sales order is created. A purpose code other than `00` is stored as an error so a cancellation is not turned into an order.

### 855 outbound, when the sales order is confirmed

Built only when 855 is enabled. State **Ready**. Not sent.

| JSON | Odoo |
| --- | --- |
| Envelope `sender.isaId` / `receiver.isaId` | Settings sender id / partner ISA id |
| `stream` | Partner stream, or the Settings stream |
| BAK03 | `client_order_ref` |
| BAK01 / BAK02 | `00` / partner acknowledgement type (default `AC`) |
| BAK04 / BAK date1 | order date / acknowledgement date (today) |
| REF department | `dt_edi_department` when it is set |
| N1 `BT` / `ST` | customer company / ship-to, with the configured identifier |
| PO1 | case quantity, case price, identifiers in the partner's order |
| ACK01 | `dt.edi.partner._line_ack_status` (default `IA` for every line) |

### 856 outbound, when an outgoing delivery is validated

| JSON | Odoo |
| --- | --- |
| BSN02 | picking name |
| BSN05 | partner hierarchy code, or `0004` for order level and `0001` for pack level |
| HL | Order level: shipment → order → item. Pack level: shipment → order → pack → item |
| Pack mark | package name, or the picking name when the move line has no destination package. Qualifier defaults to `GM`. This is not an SSCC-18 |
| LIN / SN1 | product identifiers and shipped quantity in cases |
| Lot / best-before | omitted unless **Include lot and best-before** is on, and only when the delivery actually has a lot. Best-before is read from `expiration_date` when that field exists. No lots is not an error |

### 810 outbound, when a customer invoice is posted

| JSON | Odoo |
| --- | --- |
| BIG02 | invoice number |
| BIG04 | the single customer PO on the invoiced sales orders. Several POs on one invoice is an error |
| IT1 | case quantity and case price |
| TDS | `amount_total` or `amount_untaxed`, as implied decimals (X12 N2) or a decimal amount |
| TXI | only when **Send tax** is on |
| ITD | only when the payment term has a number of days |

Credit notes are not built.

## Loblaw DSD

**Apply Loblaw DSD** opens a confirmation and then fills the partner. The previous values are written on the chatter. Every value stays editable.

Ontario products are either 13% HST or 0% exempt. HST is tax type `BE` (810 map, pages 4 and 6). It is never sent as `GS`. A 0% exempt line has no TXI: the map says TXI is mandatory only when a tax applies (page 4 for the line, page 6 for the summary), and the type list has no exempt code. A mixed invoice therefore has one summary `TXI*BE` for the HST dollars only.

Production date `405` is sent only when a lot has `production_date`. The preset does not turn that on. Community lots do not carry a production date.

### Map choices

| Choice | Map |
| --- | --- |
| BSN01 `ZZ`, BSN05 `0001` | 856 pages 2–3 |
| Shipment HL has no parent (`HL*1**S`) | 856 page 3 lists HL01 and HL03 only |
| `REF*BM` bill of lading on the shipment | 856 page 3 |
| DTM `011` shipped and `017` estimated delivery | 856 page 3 |
| One tare (`T`) and one `MAN*GM` of 20 digits | 856 pages 5 and 8 |
| LIN qualifier `UK` only, 14-digit case GTIN | 856 page 5; 810 page 4 |
| No TD5. The preset clears the transport method | 856 map has no TD5 |
| `PID` (F / 08) and `PO4` pack count | 856 pages 5–6 |
| Lot `REF*LT`; expiry DTM `511`; production DTM `405` only when the date exists | 856 page 6 |
| `CTT` equals the number of HL segments | 856 page 6 |
| Store number `N1*92` and `REF*IT`, zero-padded to 5 on output | 856 pages 3–4; 810 page 3 |
| BIG03 PO date (`date1`) | 810 page 2 |
| DTM `002` delivery date | 810 page 3 |
| `REF*DP` department when the order or partner has one | 810 page 3 |
| Summary TXI relationship `O` and the GST/HST registration on `BE` | 810 page 6 |
| Line TXI relationship `A` when line tax is on | 810 page 4 |

### Still unconfirmed

1. ISA id `LCLPEDI` versus `LCLPRODEDI`.
2. Purchase-order length, 9 digits versus 10.
3. The department number itself. Whether No Frills uses `REF*DP` is not confirmed.
4. One `MAN` for several SKUs. The published example uses one tare. A banner that wants one SSCC per pallet is not confirmed.
5. Line-tax relationship `A` versus `O` for Wholesale Club and Independent/Affiliate invoices. The preset uses `A`.

## Open questions for the Loblaw guide

These are stored as partner fields or `TODO` hooks. Defaults are starting points, not a Loblaw implementation.

1. Which documents are mandatory, and is an order allowed to confirm before the 855 is accepted? `require_855` records the failure and does not block the order. The Loblaw DSD preset turns the 855 off.
2. Product identifier qualifier and the fallback order (buyer article, GTIN-14, UPC, vendor number, something else).
3. Ship-to identifier: GLN (`UL`), store number (`92`), or another qualifier. Is the bill-to a store, a banner, or a head office?
4. Case unit code `CA` or `CS`. Pack quantity and the GTIN indicator digit.
5. Price: case price or each price, currency, allowance/charge segments (SAC), and what mismatch is allowed.
6. Dates and their qualifiers (requested ship, requested delivery, do-not-deliver-before / after).
7. 855 acknowledgement type (`AC`, `AD`, `AT`, …) and line statuses for short ship, price change, rejection and backorder. `_line_ack_status` is the hook.
8. 856 hierarchical structure (order level vs pack level) and the BSN05 code. Is a real SSCC-18 required, and who assigns it?
9. Whether lot and best-before are required on the 856, which DTM qualifier, and whether they are mandatory when the product is not lot-tracked. This database does not track lots today. The option defaults to off.
10. Carrier SCAC, transport method, and bill of lading. The module does not depend on Odoo's delivery carriers.
11. 810 total as implied cents or a decimal, tax in TXI or in the line, terms (ITD) codes, and invoice-before-ship vs invoice-after-delivery.
12. Department, vendor number, and other REF segments that must be echoed.
13. Cancellations and changes (BEG purpose `01` / `04`). They are rejected on purpose.
14. Consolidated invoices, credits, and shortages.
15. Orderful stream and ISA qualifiers for the live partnership. Test mode and the Orderful stream are separate switches.
16. Whether Orderful will honour an idempotency header. The client sends none today. A resend in Odoo does not create a second document after the Orderful id is stored. A network failure after Orderful accepted the call but before the id was saved can still duplicate on their side. `OrderfulClient.idempotency_headers` is the hook.

## Operations

- **Fetch now** stores each polled transaction, maps 850s, and leaves other document types as errors so they are not silent.
- **Retry** on an inbound error runs the mapper again without calling Orderful. **Retry** on an outbound error sends, and Test mode still blocks that send.
- **Rebuild** replaces the JSON of a document that has not been sent.
- **Send** posts `POST /v3/transactions` once. Each outcome is stored on its own database cursor, so the caller's transaction is not committed. A second Send does nothing after the Orderful id is stored. DNS failure, connection refused, a connect timeout, and HTTP 4xx stay **Error** (transport) and can be retried. A reset, a dropped response, HTTP 5xx, a read timeout, and a 2xx with no transaction id are **Unknown**: Orderful does not document an idempotency key or a lookup by our message id, so a normal Send or Retry will not post again. **Force resend** asks for confirmation and is written on the chatter. It is refused for a rejected document, which has to be rebuilt so the new payload gets a new ST02 and GS06. **Resolve: mark as sent** and **Resolve: mark as not sent** close an Unknown document without another POST, and both are written on the chatter.
- A document left in **Sending** is marked **Unknown** by the fetch cron after `dt_edi_orderful.sending_timeout_minutes` (an integer from 1 to 1440, default 10; anything else uses 10). Mark Unknown is refused while that send is still in progress. A missing claim timestamp uses the document's write date for the cron, and an EDI manager can still mark it Unknown. Neither path sends it again.
- Send, Retry, and Force resend run the 855, 856, or 810 checks again before any POST. Those checks do not take an SSCC serial. If they fail, the state is left as it is and nothing is posted, so a sent or unknown document still needs Force resend.
- **Rebuild** is available on a rejected document. It moves the Orderful id, payload, and control numbers onto a prior-attempt message, then builds a new payload from the current order, delivery, or invoice with a new ST02 and GS06.
- An inbound **997** links when exactly one outbound document matches the AK2 transaction-set id and ST02. An AK1 group control that does not match our GS06 is written on the chatter and the document is still linked. Zero or several AK2 matches stay unlinked and are flagged. A code R does not mark Rejected on a document that was never sent.
- An inbound **864** links only from reference segments (PO number, invoice number, BSN, or another REF). Its own ST02 is never used. If nothing matches, it stays unlinked with a note.
- With Test mode on, automatic sending leaves the document **Ready** and posts a note. It does not mark the document as an error.
- A polled item is stored and committed before Orderful is told it was retrieved, including when mapping fails. One bad item does not drop the rest of the batch. An item that cannot be read (NUL bytes, or a value that is not a transaction) is stored as an error with the bytes escaped, so it is visible and is not imported twice.
- Uninstalling the module deletes its system parameters, including the API key and sender id. The base URL is checked on save and on each call: it must be https on an `orderful.com` host, with no user name and no backslash, unless `dt_edi_orderful.allow_custom_base_url` is set.
- Store numbers are matched and constrained after stripping, collapsing spaces, and case-folding.

No API key is written in code, demo data, or tests. Tests replace `OrderfulClient._http_request` and refuse any other HTTP while Odoo's test runner is active.
