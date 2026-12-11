# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Trần Hùng · MSSV: 2A202603759 · Máy đo (CPU, số lõi, OS, Python): Intel Core i5-11400H @ 2.70GHz, 6 lõi (12 luồng), Windows 11 (win32), Python 3.12.10

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/`.

## Phần A: SLI, SLO và baseline

**A1.** SLI đã chọn và lý do tách TTFT/TPOT:
- Hai SLI chính được chọn trong `submission/slo.json` là **Availability** (tỷ lệ request trả HTTP `200`, mục tiêu `99%` trong 30 ngày) và **TTFT p95** (Time To First Token, mục tiêu `<= 800 ms`).
- Lý do tách TTFT (Time To First Token) và TPOT (Time Per Output Token) thay vì dùng một con số tổng latency: với LLM streaming qua SSE, cảm nhận "phản hồi nhanh" của người dùng phụ thuộc chủ yếu vào **TTFT** (bao gồm thời gian xếp hàng chờ decode slot, retry/backoff và prefill). Trong khi đó **TPOT** phản ánh tốc độ sinh từng token tiếp theo (ở `results/baseline.json` là `8.58 ms/token` ở cả p50 và p95), và tổng latency phụ thuộc tuyến tính vào độ dài câu trả lời (`max_tokens`). Gộp chung thành một chỉ số sẽ che giấu hiện tượng xếp hàng hoặc retry kéo dài TTFT.

**A2.** p95 TTFT tự tính và so với `results/baseline.json`:
- Từ `results/baseline.json` (137 request, `status_codes: {"200": 137}`, `success_rate = 1.0`, `good_rate = 1.0`):
  - `ttft_ms`: p50 = `125.0 ms`, p95 = `187.0 ms`, p99 = `281.0 ms`.
  - `tpot_ms`: p50 = `8.58 ms`, p95 = `8.58 ms`.
  - Tự tính chỉ số phân vị thứ `int(0.95 * 137) = 130` (0-indexed) trên danh sách `ttft_ms` đã sắp xếp trong `results/baseline.requests.jsonl` khớp hoàn toàn với `187.0 ms` trong `results/baseline.json`. Kết luận `meets_slo = true`.

**A3.** Error budget 30 ngày (phút, số request lỗi ở 300 req/phút):
- Với SLO availability = `99%` trong `30 ngày` (`30 * 24 * 60 = 43.200 phút`):
  - Error budget theo thời gian: `1% * 43.200 = 432 phút` (7 giờ 12 phút).
  - Ở lưu lượng `300 req/phút`, tổng số request trong 30 ngày là `43.200 * 300 = 12.960.000 request` -> ngân sách lỗi cho phép tối đa `1% * 12.960.000 = 129.600 request lỗi`.

## Phần B: Resilience dưới chaos

**B1.** Bảng trước/sau theo từng hook:

| Thay đổi | errors: success / p95 / amp | outage: success / p95 / amp | ratelimit: success / p95 / amp |
|---|---|---|---|
| starter (`results/before/chaos.json`) | `0.7681` / `157.0 ms` / `1.0x` | `0.0` / `null` / `1.0x` | `0.8519` / `188.0 ms` / `1.0x` |
| policy hoàn chỉnh: `is_retryable` + `backoff_delay` (full jitter, cap 0.25s) + `CircuitBreaker` (threshold 4, reset 3s) + `fallback-small` (`results/chaos.json`) | `1.0` / `219.0 ms` / `1.29x` | `1.0` / `140.0 ms` / `1.217x` | `0.8642` / `453.0 ms` / `1.58x` |

**B2.** Status được retry và lý do:
- `is_retryable(status)` retry các mã `(429, 502, 503, 504)`:
  - `503` (overloaded) và `429` (rate limited): lỗi tạm thời từ provider, thử lại sau backoff có khả năng thành công.
  - `502` và `504`: lỗi mạng hoặc timeout do gateway sinh ra khi gọi provider.
  - Không retry `400` (client error / unknown model) vì gửi lại cùng request vẫn thất bại và gây lãng phí tải.

**B3.** Đánh đổi `retry-after` với TTFT ở `ratelimit`:
- Khi provider cắt ITPM xuống 15k/key, phản hồi `429` kèm `retry-after >= 1s`. Nếu ngủ đúng `retry-after` (>= 1000 ms), bản thân thời gian chờ đã vượt ngưỡng SLO TTFT `800 ms` khiến request dù trả `200` vẫn bị tính là không đạt `good_rate`.
- Do đó trong `backoff_delay`, ta tôn trọng `retry-after` nhưng áp trần `max_delay_s = 0.25s` kết hợp jitter (`[0.5 * cap, cap]`). Kết quả trong `results/chaos.json` ở kịch bản `ratelimit`: `p95 TTFT = 453.0 ms` (vẫn nằm gọn dưới 800 ms), `success_rate = good_rate = 0.8642`, và hệ số khuếch đại tải giữ ở mức `1.58x <= 1.6x`.

## Phần C: Công bằng giữa tenant và load shedding

**C1.** Cách chọn `tenant_rate_per_s`, `tenant_burst`:
- Năng lực thực tế của provider `main-large` (~6 decode slot, mỗi request ~0.37s) rơi vào khoảng ~15–16 req/s. Tenant bình thường `shop` gửi `5 req/s`, còn `noisy` spam `30 req/s`.
- Chọn `tenant_rate_per_s = 10.0` và `tenant_burst = 12` giúp:
  - Tenant bình thường (`shop` ở 5 req/s, kể cả khi có burst Poisson) gần như không bao giờ bị chặn 429.
  - Tenant `noisy` (30 req/s) bị cắt ngay tại gateway bằng `429 tenant_rate_limit` (194/305 request trong `results/fairness.json`), không làm cạn decode slot của hệ thống.

**C2.** 503 sớm so với xếp hàng, số `shop`/`noisy` trước và sau:
- Nếu không có load shedding (`max_inflight = 1000`), mọi request tràn vào xếp hàng chờ decode slot, làm TTFT tăng vọt vượt 800 ms và kéo tụt `good_rate` của cả tenant bình thường.
- Đặt `max_inflight = 12` và shed sớm khi `recent_p95_ttft_ms > 700.0 ms` giúp trả `503 shed` ngay lập tức cho phần tải dư thay vì xếp hàng.
- Kết quả trong `results/fairness.json`:
  - `shop`: `36` request, `success_rate = 0.9444`, `good_rate = 0.9444` (>= 0.9), `ttft_ms.p95 = 359.0 ms` (chỉ 2 request bị `503`).
  - `noisy`: `305` request, `429` = 194, `503` = 5, `200` = 106, `good_rate = 0.3475`, `ttft_ms.p95 = 453.0 ms`.

**C3.** Token bucket khi có nhiều replica và bản production:
- Trong lab hiện tại, `TokenBucket` nằm trong bộ nhớ của một tiến trình gateway duy nhất (bảo vệ bằng `threading.Lock()`).
- Khi chạy nhiều replica trong production, mỗi replica giữ bucket riêng sẽ khiến hạn mức thực tế bị nhân lên theo số replica. Giải pháp production là dùng kho trạng thái chia sẻ như **Redis** (chạy Lua script nguyên tử để cập nhật token bucket hoặc sliding window theo `tenant_id`), kèm cơ chế fallback local rate-limit nếu Redis gặp sự cố.

## Phần D: Capacity, đầu gối, Little's law

**D1.** Đầu gối trước và sau, goodput theo offered:
- Số liệu từ `results/ramp.csv` và `results/ramp_meta.json`:
  - `4 req/s`: goodput `3.50`, p95 TTFT `172.0 ms`, `good_rate = 1.0`.
  - `8 req/s`: goodput `6.33`, p95 TTFT `203.0 ms`, `good_rate = 1.0`.
  - `12 req/s`: goodput `11.83`, p95 TTFT `391.0 ms`, `good_rate = 1.0`.
  - `16 req/s`: goodput `16.67`, p95 TTFT `469.0 ms`, `good_rate = 0.9524` (`first_step_below_slo_rps = 16`).
  - `20 req/s`: goodput `16.33`, p95 TTFT `469.0 ms`, `good_rate = 0.8448`.
  - `24 req/s`: goodput `16.83`, p95 TTFT `500.0 ms`, `good_rate = 0.6966`.
  - `28 req/s`: goodput `16.83`, p95 TTFT `516.0 ms`, `good_rate = 0.5706`.
- Điểm đầu gối (knee) xuất hiện tại `16 req/s`. Nhờ `TokenBucket` và `should_shed`, khi tải tăng lên `28 req/s`, goodput không bị sụp mà giữ vững ở `16.83 req/s` (đạt `100%` của `max_goodput_rps = 16.83`, vượt xa ngưỡng >= 80%), đồng thời p95 TTFT vẫn ổn định ở `516.0 ms <= 800 ms`.

**D2.** Kiểm Little's law:
- Định luật Little: `L = lambda * W`.
- Với `main-large` có `L = 6` decode slot (`vlab/provider.py`), thời gian giữ slot trung bình mỗi request là `W ≈ TTFT + 31 * TPOT ≈ 0.12 + 31 * 0.008 = 0.368 s`.
- Lưu lượng bão hòa lý thuyết: `lambda = L / W ≈ 6 / 0.368 ≈ 16.3 req/s`. Con số này khớp sát với điểm đầu gối `16 req/s` và `max_goodput_rps = 16.83 req/s` đo được trong `results/ramp_meta.json`.

**D3.** Số replica cho 60 req/s và giả định:
- Nếu mỗi replica (kèm 1 nhóm 6 decode slot độc lập) đạt đầu gối an toàn ở ~15–16 req/s (giữ `good_rate >= 0.99` ở ~12–15 req/s), để phục vụ `60 req/s` cần tối thiểu `ceil(60 / 15) = 4` replica; cộng thêm dự phòng N+1 và headroom cho burst Poisson (~25%), nên triển khai **5 đến 6 replica**.
- Giả định: tải được cân bằng đều giữa các replica, mỗi replica có quota ITPM và decode slot độc lập (không dùng chung nút cổ chai provider), và phân bố độ dài prompt/output giữ nguyên (`max_tokens = 32`).

## Phần E: Cảnh báo, runbook, postmortem

**E1.** Ngưỡng và % budget mỗi rule:
- Cấu hình trong `submission/alerts.json` và kết quả kiểm chứng trên 30 ngày mô phỏng ở `results/alerts.json` (SLO 99%, budget = 1%):
  1. `fast-burn-page` (`severity: page`, `long_window = 60 phút`, `short_window = 5 phút`, `burn_rate = 14.4`): tiêu thụ `14.4 * (1 / 720) = 2%` error budget trong 1 giờ. Bắt `fast_burn` sau `34 phút` (`page_delay_min = 34`), không bị kích bởi `blip` 3 phút hay 6 spike 1 phút (`noise = 0`).
  2. `slow-burn-page` (`severity: page`, `long_window = 360 phút`, `short_window = 30 phút`, `burn_rate = 6`): tiêu thụ `6 * (6 / 720) = 5%` error budget trong 6 giờ. Bắt `slow_burn` sau `273 phút` (`page_delay_min = 273`), `noise = 0`.
  3. `chronic-ticket` (`severity: ticket`, `long_window = 1440 phút`, `short_window = 120 phút`, `burn_rate = 1.5`): tiêu thụ `1.5 * (24 / 720) = 5%` error budget trong 24 giờ. Bắt `chronic` sau `1117 phút` (`ticket_delay_min = 1117`) mà không gây `page` (`chronic_paged = false`, `noise = 0`).
- Tổng hợp `results/alerts.json`: `fast_burn_paged: true`, `slow_burn_paged: true`, `chronic_ticketed: true`, `chronic_paged: false`, `blip_paged: false`, `noise_pages: 0`.

**E2.** Runbook cảnh báo page nhanh:
1. **Xác nhận phạm vi & tác động (0–5 phút):** Kiểm tra dashboard SLO (availability, TTFT p95, tỷ lệ `429`/`503`/`504`) và log JSON theo `app.tenant`, `gen_ai.response.model`, `reason`.
2. **Khoanh vùng nguyên nhân:**
   - Nếu `reason = provider_503` tăng đột biến trên `main-large`: kiểm tra trạng thái provider và xác nhận `CircuitBreaker` đã mở để chuyển sang `fallback-small`.
   - Nếu `reason = provider_429`: kiểm tra hạn mức ITPM theo key và xem có tenant nào đang spam bất thường không.
   - Nếu `reason = shed` hoặc `tenant_rate_limit`: xác định noisy neighbour và kiểm tra số `inflight`.
3. **Giảm thiểu (Mitigation):** Ép chuyển traffic sang `fallback-small` nếu breaker chưa mở, hạ tạm `tenant_rate_per_s` cho tenant gây nhiễu, hoặc tăng replica / mở rộng quota ITPM với provider.
4. **Xác minh phục hồi & đóng sự cố:** Theo dõi short window (5 phút) hạ xuống dưới ngưỡng burn rate 14.4x, TTFT p95 < 800 ms và availability > 99% liên tục ít nhất 15 phút trước khi đóng cảnh báo.

**E3.** Postmortem sự cố `fast_burn` (≤ 1 trang):
- **Tóm tắt:** Sự cố `fast_burn` xảy ra từ phút `7800` kéo dài `60 phút` với tỷ lệ lỗi `25%`, tiêu thụ `4.66%` tổng error budget 30 ngày (`results/alerts.json`).
- **Diễn biến (Timeline):**
  - `T+0 phút`: Tỷ lệ lỗi tăng vọt từ nền `0.1%` lên `25%`.
  - `T+34 phút`: Luật `fast-burn-page` (60m/5m, burn rate 14.4x) kích hoạt cảnh báo `page` đến trực vận hành.
  - `T+58 phút`: Luật `chronic-ticket` ghi nhận thêm ticket theo dõi.
  - `T+60 phút`: Tỷ lệ lỗi trở về mức nền `0.1%`, hệ thống phục hồi.
- **Nguyên nhân gốc rễ (không đổ lỗi):** Provider chính phát sinh lỗi `503` diện rộng trong 60 phút, vượt ngưỡng chịu đựng nếu không chuyển hướng kịp sang model dự phòng.
- **Điều làm tốt:** Cảnh báo multi-window multi-burn-rate đã phát hiện sự cố thực mà không tạo cảnh báo giả (`noise_pages = 0`, bỏ qua `blip` 3 phút).
- **Hành động khắc phục (Action Items):**
  1. Đảm bảo `CircuitBreaker` và `fallback-small` luôn được bật và kiểm thử định kỳ bằng kịch bản chaos.
  2. Bổ sung thêm cặp cửa sổ ngắn hơn (ví dụ 30m/2m nếu cần giảm thời gian phát hiện dưới 34 phút) sau khi đánh giá rủi ro nhiễu với `blip`.
  3. Tự động hóa bước kiểm tra trạng thái provider và chuyển fallback trong runbook.

## Ghi chú dùng AI

Sử dụng trợ lý AI để hỗ trợ đọc hiểu đề bài, cấu trúc repo và các khái niệm SRE trong bài lab.
