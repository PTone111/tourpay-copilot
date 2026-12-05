# TourPay Copilot

_Built by John together with AI coding agents (Claude Code and Codex). I set the goals, made the judgment calls and verified the results; the agents wrote and ran much of the code._

An AI payment assistant for tourists in Vietnam, built on the **PayPal Orders API (sandbox)**.

**The problem.** Vietnamese shops price in Vietnamese dong (VND), but PayPal cannot settle in VND. A foreign tourist who wants to pay with PayPal needs someone to add up the bill, convert it, create a payment link and reconcile it, often across a language barrier.

**What it does.** Tell it, in Chinese, English or Vietnamese, something like `3 x 45k + 80k, pay in USD`. It sums the items, converts at a live mid-market rate, creates a PayPal sandbox order, returns the payer link, checks the order, captures the payment once the payer has approved it, and produces a receipt in the payer's language. It can refund a completed payment (**always in two steps**: `refund` shows the order and amount and refunds nothing; only a following `confirm refund` for that same order, within 2 minutes, sends the refund), shows a **merchant reconciliation dashboard** (today in Vietnam time, all-time, by currency) with CSV export, and answers "how can I pay in Vietnam?" with honest, general information.

## Design principle: the model never touches money
Language models are good at understanding messy requests and bad at arithmetic. So:
- The **AI brain** only extracts intent, amount, currency and order id from a message, and answers small talk.
- Every **amount, rate, PayPal call and receipt** comes from deterministic code (`tourpay/tools.py`, `fx.py`, `paypal_client.py`) with tests.
- With no API key it runs entirely on built-in rules, so the demo never depends on a network model.

## Quick start for judges (no accounts or keys needed)
Requires Python 3.9+ and nothing else (standard library only).
```bash
git clone https://github.com/PTone111/tourpay-copilot && cd tourpay-copilot
python3 -m unittest discover -s tests      # 104 tests, offline
python3 -m tourpay                          # open http://localhost:8080
```
Without credentials the app runs in **mock PayPal + built-in rules** mode (clearly labelled in the page header). On the page, send `3 x 45k + 80k, pay in USD`, open the mock approval link, then say `confirm payment`, `status`, `refund` (it only shows a summary) followed by `confirm refund` (中文：`退款` → `确认退款`；Tiếng Việt: `hoàn tiền` → `xác nhận hoàn tiền`), or look at the merchant dashboard. Messages that merely mention refunding ("please don't refund", `不要退款`, "what is your refund policy?") never refund anything.

## Two-channel homestay deposit: SePay VietQR + PayPal (added 2026-11-20)
A Vietnamese homestay takes a **500,000 VND deposit**. The merchant opens each deposit order on **one** channel, **SePay VietQR** (new) or **PayPal** (the original, unchanged), sees both in the same order list, and the order can be settled only once. Payment instructions are shown in Vietnamese, Chinese and English. Money, status and every gateway event are handled by deterministic code (`tourpay/sepay.py`, `tourpay/tools.py`), never by the model.

**Run it (no accounts, keys or network needed; Python 3.9+, standard library only):**
```bash
python3 -m unittest discover -s tests          # 104 tests
python3 -m tourpay                              # http://localhost:8080  (badges: PayPal: MOCK, SePay: MOCK (simulated))
python3 scripts/demo_dual_channel.py            # the whole scenario, scripted, throw-away store; prints the merchant view
```
**In the browser** (`http://localhost:8080`): section *1. Create a deposit order* → pick **SePay VietQR** or **PayPal**, 500,000 VND, a language → *Create deposit order* (instructions appear with vi / 中文 / en tabs) → *Open payment page*.
- SePay (simulated page, yellow **SIMULATED** banner): *Pay exactly 500,000 VND*, then *Replay the same notification* (duplicate, not counted twice) and *Send a wrong amount* (rejected, order stays unpaid).
- PayPal (mock approval page, unchanged): *Approve payment*; you return and the app captures it.
- Section *2. Merchant view*: every order with **channel**, **mode** (`SIMULATED` / `OFFICIAL SANDBOX`), **original VND amount**, charged amount, **PAID via …** and paid time (Vietnam time); per-channel totals; the **Gateway events** table (accepted / duplicate / already_settled / rejected with the reason). `download CSV` has `channel` and `mode` columns. Screenshot of this run (simulated, rendered from the live API data by `scripts/snapshot_ui.py`): `docs/evidence/merchant-view-simulated.png`.
- Extra IPN tests against the running app: `python3 scripts/simulate_sepay_ipn.py --invoice TP-DEP-XXXXXXXXXX [--amount 499000] [--txn SAME-ID-AGAIN] [--secret wrong]` (localhost only; prints the HTTP status and outcome).

**How a SePay payment becomes "paid" (the rules the tests pin down):** only `POST /sepay/ipn` can mark a SePay order paid. The return URL in the browser never does. The IPN must carry the right `X-Secret-Key` (constant-time compare; no secret configured = refuse everything, HTTP 503), be well-formed, be `ORDER_PAID` with `CAPTURED`/`APPROVED`, name one of *our* SePay orders (`order_invoice_number`) of the same mode, be in VND, and match the order amount **exactly** in both `order_amount` and `transaction_amount`. Then, under a lock, the order is settled at most once: the same event again → `duplicate` (HTTP 200, no change); a different transaction for an already-paid order → `already_settled` (200, not counted, flagged in the event table); wrong amount/currency → 409; unknown order → 404; bad secret → 401; malformed → 400; `TRANSACTION_VOID` → logged and ignored (no refunds or voids in this demo). The event log keeps only invoice, event key, amount and outcome (no card data, no secrets). A PayPal order cannot be settled through the SePay route, and a SePay order cannot be captured/refunded through the PayPal code.

**Modes, always labelled.** *SIMULATED* = offline, no gateway involved: the simulated SePay page builds an IPN-shaped event and sends it through the same verification code as the real endpoint (local mock secret, simulation routes disabled once sandbox credentials are set). *OFFICIAL SANDBOX* = real credentials configured. There is no production switch anywhere.

### What is verified, what is not (SePay)
| Item | Status |
|---|---|
| Signing function against an independent `openssl` HMAC-SHA256/base64 vector; field order and "skip empty/0" rule from the docs | **verified** (offline test) |
| IPN verification, settle-once, duplicate / wrong amount / unknown order / bad secret / malformed / concurrency (8 and 16 threads, with a widened race window) / restart persistence / HTTP surface / localhost + tunnel-host guard | **verified** (offline tests; the core guards were also checked by temporarily breaking them and watching the tests fail) |
| Two-channel flow in the browser and merchant view | **verified** on a real local server (`python3 -m tourpay`), simulated mode, plus `docs/evidence/merchant-view-simulated.png` |
| SePay accepted a TourPay-signed 500,000 VND `BANK_TRANSFER` checkout, displayed VietQR, returned to localhost, and delivered an authenticated `ORDER_PAID` IPN (HTTP 200) that changed the order to paid | **Verified in SePay's official sandbox on 2026-11-20** (simulated payment, no actual transfer). [Sanitized evidence](docs/evidence/sepay-official-sandbox-20261120.json). Provider retry behavior was not measured. |
| `NAPAS_BANK_TRANSFER` | **Only** confirmed that SePay's sandbox generates a VietQRGlobal sandbox QR ([screenshot, QR redacted](docs/evidence/sepay-napas-sandbox-qr-20261120.png)). Cross-border wallet scanning and settlement were **not** verified; this project does **not** claim that a PayPal app can scan a merchant VietQR, and nothing here is production-supported. |
| Response codes for refused IPNs (401/404/409/422/503) | my design; the docs only say to answer HTTP 200 on success, retry behaviour is undocumented |
| Vietnamese/Chinese instruction wording | AI-written, needs native review |

### Re-verify against the official SePay sandbox (needs your own sandbox credentials)
1. Register and get sandbox credentials as described at https://developer.sepay.vn/vi/cong-thanh-toan/sandbox (Merchant ID + Secret Key `spsk_test_…`, shown once).
2. In the SePay dashboard (*Cổng thanh toán → Cấu hình → IPN*) set Auth Type `SECRET_KEY`, choose an IPN secret, and set the IPN URL to `https://<your-tunnel-host>/sepay/ipn`. SePay cannot reach localhost, so run a tunnel yourself (e.g. ngrok) to `localhost:8080`; none is bundled.
3. `cp .env.example .env` and fill `SEPAY_MERCHANT_ID`, `SEPAY_SECRET_KEY`, `SEPAY_IPN_SECRET`, `SEPAY_IPN_HOST=<your-tunnel-host>` (only this host is accepted, and only on `POST /sepay/ipn`; every other route stays localhost-only). Start `python3 -m tourpay`: the badge must read `SePay: SANDBOX (official)` and the simulation page disappears.
4. Create a SePay deposit → *Open payment page* → *Continue*: the browser posts the signed form to `https://pay-sandbox.sepay.vn/v1/checkout/init`. Pay in the sandbox.
5. **Pass:** SePay's IPN arrives, an `accepted` row appears in *Gateway events*, and the order shows `PAID via SePay VietQR`, 500,000 VND, mode `OFFICIAL SANDBOX`. Re-send the same IPN from the SePay dashboard if it offers that: expect `duplicate`. **Fail signals to report, not patch around:** SePay rejects the signature, no IPN arrives, or the IPN field names/amount format differ from the docs.

### SePay sources (read 2026-11-20)
- https://developer.sepay.vn/vi/cong-thanh-toan/sandbox : sandbox hosts (`pay-sandbox.sepay.vn` checkout, `pgapi-sandbox.sepay.vn` REST), credential steps, sandbox money is simulated.
- https://developer.sepay.vn/vi/cong-thanh-toan/gioi-thieu : flow (create order → customer pays by VietQR/NAPAS QR/card → bank confirms → IPN to the merchant; do not rely on `return_url` alone), method list.
- https://developer.sepay.vn/vi/cong-thanh-toan/luong-thanh-toan and `/API/don-hang/form-thanh-toan` (linked from the navigation): checkout form fields, `payment_method` values, HMAC-SHA256 signature, signed-field order, VND only.
- https://developer.sepay.vn/vi/cong-thanh-toan/IPN : IPN payload (`notification_type`, `order.order_invoice_number`, `order_amount`, `transaction.transaction_id`, …), `X-Secret-Key` header, answer HTTP 200.
Not used: the REST order lookup (endpoint details not read), card and NAPAS QR methods, recurring payments.

### Not in scope
Merchant accounts/login, production deployment, a homestay back office, cross-channel refunds, SePay refunds/voids. The PayPal part keeps its original sandbox-only constraints; its chat flow, refund confirmation and CSV are unchanged (CSV gained two trailing columns).

## Run it against the real PayPal sandbox and a real model (optional)
No test credentials are shipped (they would be secrets); you create your own free ones in a few minutes:
1. At developer.paypal.com open **Apps & Credentials → Sandbox** and use (or create) a REST app; copy its Client ID and Secret.
2. `cp .env.example .env`, fill `PAYPAL_CLIENT_ID` and `PAYPAL_CLIENT_SECRET`, restart. The header badge shows `PayPal: SANDBOX`. `python3 scripts/verify_sandbox.py` checks the credentials without printing them.
3. Click **Pay with PayPal (sandbox)** on an order and log in with a sandbox *personal* (buyer) account from **Testing tools → Sandbox accounts**; the app captures automatically when you return.
4. AI brain (optional, priority in this order): `GEMINI_API_KEY` (free tier, used in the demo video), `ANTHROPIC_API_KEY` (Claude, default model `claude-haiku-5-5`), or `LLM_BASE_URL` for any OpenAI-compatible server.

## AI tools used, and how
- **In the product (runtime): Google Gemini** (`gemini-3.5-flash-lite`, free tier, with fallbacks). It reads messy bills the rules cannot (Chinese numerals such as 三杯咖啡每杯四万五, Vietnamese number words), decides pay-vs-quote intent and answers small talk. Its output is validated and it never computes or sees money. Optional alternatives: Claude (Anthropic API) or any OpenAI-compatible server (neither verified live).
- **PayPal developer platform:** Orders v2 (create, get, capture) and Payments v2 refunds, sandbox environment.
- **In development: Claude Code and Codex** wrote and ran much of the code and tests under my direction.

## New work during the hackathon
The whole project was created during the Submission Period (first commit 2026-10-31; see the git history). No prior code was reused.

## Demo captions (only for recording the demo video)
Set `DEMO_CAPTIONS=1` to enable a caption bar that a script can drive through `POST /api/caption`. It is off by default and has no effect otherwise.

## What is tested, and what is not (honest status)
- Tested (offline, deterministic, 104 tests; the 47 SePay/two-channel ones are described above, 11 are pre-publication regression tests - a PayPal capture counts as paid only when the capture itself is COMPLETED (at capture time and when a later status query sees it complete; a refunded order is never rolled back), and `/api/deposit` answers 400 for non-ASCII-digit or overlong amounts - and the original 46 are:) amount parsing in zh/en/vi, FX maths with `Decimal` (exact, round half up, zero-decimal currencies), hostile inputs (dates, phone numbers, negatives), localhost-only request guards (Host/Origin checks), the full order lifecycle against a built-in **mock** PayPal, refunds, the merchant summary and CSV, multi-language replies, demo limits, a minimum-amount guard, unsupported-currency fallback, the refund/capture guard (negated and question-form messages in zh/en/vi never reach the PayPal client, refunds need a same-order confirmation that expires, a fake model's `refund` intent can only propose; checked by counting calls to a spy mock client), and the **real HTTP server** on an ephemeral port (full flow, 404s, oversized input).
- **Verified against the real PayPal sandbox (2026-10-31):** OAuth, order creation (`PAYER_ACTION_REQUIRED`), buyer approval on the sandbox checkout, automatic capture through the return URL, final status `COMPLETED` with a capture id, and a full refund (`REFUNDED`). The refund in that run used the earlier one-step flow; the new two-step confirmation flow has been tested against the mock only, not re-run on the real sandbox. `scripts/verify_sandbox.py` checks credentials without printing them.
- **Model-assisted path verified live with Gemini (free tier, 2026-10-31):** Chinese numerals, Vietnamese number words, English number words, pay-vs-quote intent and off-topic refusal; plus offline tests with a fake model, including bad/unsafe model output. Model names go stale (`gemini-2.5-flash` returned 404 for a new account), so `Gemini` tries fallback models on 404/429/503. **Not verified live:** the Claude and OpenAI-compatible HTTP calls (need a key); every model error falls back to the rules brain.
- Free-tier note: Google may use free-tier prompts to improve its models, so the app only sends the one-line bill message, never personal data.
- Vietnamese strings were written with AI help and **need review by a native speaker**.
- The 12 supported currencies (AUD, CAD, EUR, GBP, HKD, JPY, MYR, PHP, SGD, THB, TWD, USD) were each probed against the real sandbox on 2026-10-31; CNY was rejected by PayPal (`CURRENCY_NOT_SUPPORTED`) and is therefore not offered.

## Limits and legal notes
Single-merchant demo: the agent remembers the last order per process, there is no authentication, and the server listens on localhost only. Amount parsing is rule-based with a model fallback; the app always echoes the interpreted VND amount and the converted value before the payer approves.

Sandbox only: no real money moves. Rates are mid-market; PayPal applies its own spread and fees. Cryptocurrency is not legal tender for payments in Vietnam, and this project does not handle crypto. General information only, not legal or financial advice.

## Layout
`tourpay/parse.py` (zh/en/vi amounts, currency, language) · `fx.py` (Decimal FX) · `paypal_client.py` (Orders v2 + refunds + mock) · `tools.py` · `sepay.py` (SePay signing, IPN parsing, modes) · `agent.py` (rules first, optional model; refund confirmation state) · `guard.py` (negation / question / command classifier and confirmation phrases) · `i18n.py` · `server.py` · `static/index.html` · `scripts/` (`verify_sandbox.py`, `demo_dual_channel.py`, `simulate_sepay_ipn.py`, `snapshot_ui.py`) · `tests/`
