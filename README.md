# VietTTS — Đánh giá TTS tiếng Việt

Ứng dụng nội bộ để người thật đánh giá **Single Audio** theo rubric **Micro/Macro**. Mỗi evaluator xử lý cùng một bộ dữ liệu và có tối đa một phiếu hiện hành cho mỗi mẫu. Dữ liệu nghiên cứu nằm trong `data/`, ngoài Git; kho mã không kèm audio hoặc nhãn giả.

## Khởi động

Cần Python 3.10 trở lên; ứng dụng chỉ dùng thư viện chuẩn, SQLite và trình duyệt.

| Hệ điều hành | Máy hiện tại | Mạng nội bộ tin cậy |
| --- | --- | --- |
| Windows | `start_windows.bat` | `start_windows_lan.bat` |
| Linux | `./start_local.sh` | `./start_lan.sh` |
| macOS | `./start_local.sh` hoặc `start_macos.command` | `./start_lan.sh` hoặc `start_macos_lan.command` |

Trên Linux/macOS, dùng `sh start_local.sh` hoặc `sh start_lan.sh` nếu file mất quyền chạy. Windows hỗ trợ `python` và `py -3`. Thêm `--port PORT` để đổi cổng. Lần đầu chạy, lưu mật khẩu `admin` in trên terminal, rồi mở [http://localhost:8765](http://localhost:8765). Có thể đặt `TTS_ADMIN_PASSWORD` (ít nhất 8 ký tự) trước lần chạy đầu.

Chế độ LAN dùng `http://<IP-máy-chủ>:8765` trên mạng tin cậy. Máy chủ HTTP này không dành cho Internet công cộng.

## Giao thức gán nhãn hiện tại

Người chấm nghe audio, đối chiếu văn bản mục tiêu và hoàn tất ba nhóm **Micro**. Mỗi nhóm phải chọn rõ **Không có lỗi** (lưu danh sách rỗng) hoặc chọn một hay nhiều lỗi. Chấp nhận cách đọc số, tên và chữ viết tắt đã được duyệt.

| Nhóm / trường | Lựa chọn |
| --- | --- |
| Lỗi đọc và phát âm / `reading_pronunciation` | `omission` Thiếu: bỏ từ, cụm hoặc cuối câu; `insertion` Thêm: thêm từ/cụm; `substitution` Thay: đọc thành từ, số, tên hoặc đơn vị khác; `repetition` Lặp: lặp ngoài văn bản; `unclear_pronunciation` Phát âm chưa rõ: âm/thanh chưa rõ nhưng vẫn nhận ra từ đích. |
| Lỗi thời gian / `timing` | `wrong_pause` Ngắt sai chỗ: ngắt giữa từ ghép/cụm cần liền; `pause_duration` Nghỉ quá dài hoặc ngắn: khựng hoặc dính vế; `speed` Đọc quá nhanh hoặc chậm: dồn hoặc kéo dài bất thường. |
| Lỗi tín hiệu / `signal` | `distortion` Rè hoặc vỡ tiếng; `volume_jump` Nhảy âm lượng; `extraneous_sound` Tiếng rít hoặc tiếng lạ. |

Sau đó chấm ba tiêu chí **Macro** độc lập bằng số nguyên 0–2:

| Trường / tiêu chí | 0 — Bất hợp lý rõ | 1 — Hơi gượng | 2 — Phù hợp |
| --- | --- | --- | --- |
| `pause_placement` / Vị trí và độ dài ngắt | Ngắt sai cụm hoặc nghỉ dài làm đứt ý. | Hơi khựng nhưng vẫn rõ ranh giới cụm. | Vị trí và độ dài ngắt giúp theo dõi ý câu. |
| `rhythm_speed` / Nhịp và tốc độ | Đọc dồn hoặc kéo đến mức khó theo dõi. | Có đoạn hơi dồn hoặc kéo nhưng vẫn dễ hiểu. | Tốc độ phù hợp, các cụm được đọc trôi. |
| `emphasis` / Nhấn nhá | Cách nói mạnh nhẹ làm lệch trọng tâm. | Có chỗ mạnh hoặc nhẹ hơi gượng. | Cách nói mạnh nhẹ hợp với nội dung. |

`note` là tùy chọn. `invalid` dành cho file/dữ liệu hỏng không thể chấm; `skipped` là bỏ qua. Cả hai cần lý do và không tính là phiếu hoàn thành. Audio đọc sai nội dung vẫn được ghi ở Micro. Dữ liệu độ tự tin cũ được giữ trong lịch sử nhưng biểu mẫu hiện tại không thu thập trường này.

## Sử dụng theo vai trò

**Quản trị viên:** nạp audio thật và transcript, điền `kind` và `model` trực tiếp hoặc trong [manifest_template.json](manifest_template.json). Hệ thống ghép hai trường thành **Phân loại** theo dạng `<kind>_<model>`. Phân loại, audio tham chiếu, chỉ dẫn phong cách và metadata nguồn chỉ hiện với admin. Tạo tài khoản riêng cho từng evaluator. Dashboard hiển thị tiến độ, lỗi Micro và trung bình Macro theo Phân loại; bấm evaluator để xem hành vi hoặc **Xem chi tiết** để xem bảng kết quả theo mẫu. Ba cột Macro trong bảng là trung bình các phiếu hoàn thành; các cột Micro giữ lựa chọn của từng evaluator. QC trình bày phân bố, mức đồng thuận và độ chênh điểm, không tự suy ra nhãn đúng.

**Evaluator:** nghe audio và đối chiếu văn bản mục tiêu. Ba section **Micro** (ba nhóm), **Macro** (ba tiêu chí) và **Ghi chú/gửi phiếu** nằm trong cùng một phiếu cuộn, không cần chuyển bước. Trên màn hình rộng, ba nhóm Micro và ba tiêu chí Macro được xếp thành ba cột. Micro không hiện số thứ tự trên lựa chọn; Macro hiện lựa chọn theo thứ tự 2, 1, 0. Gửi phiếu xong, hệ thống tự mở mẫu chưa gửi tiếp theo. Bên trái là lưới **Tiến độ** cuộn riêng: xanh pastel = hoàn tất, đỏ = không thể chấm, trắng = chưa gửi/bỏ qua, vàng = đánh dấu. Bấm số để mở lại mẫu và chỉnh sửa phiếu của mình; bản trước được lưu trong lịch sử. Nút cờ cạnh Audio đánh dấu mẫu cần xem lại. Thanh công cụ trái mở bằng nút hamburger và tự đóng khi bấm ra ngoài.

Khi tiêu điểm nằm trong một nhóm Micro, phím `0` chọn Không có lỗi và `1–5` bật/tắt lỗi theo thứ tự liệt kê. Khi tiêu điểm nằm trong một tiêu chí Macro, `0–2` chọn điểm. `Enter` gửi phiếu khi đã đủ dữ liệu và không đặt tiêu điểm trên nút; `Space` phát/dừng audio ngoài các nút và trường nhập; `Tab` chuyển tiêu điểm. Nháp được lưu tự động.

## Lịch trộn mẫu

Trong **Dashboard → Lịch trộn mẫu**, admin đặt số phiên cho mỗi đợt, mặc định 10. Nếu có ít mẫu hơn, chỉ tạo phiên có mẫu. Mỗi đợt chia số mẫu của từng Phân loại giữa các phiên với chênh lệch tối đa một mẫu và tìm cách giảm chênh lệch tổng thời lượng. Hệ thống dùng `private_metadata.script_id` hoặc transcript chuẩn hóa để nhận diện nội dung lặp khi trộn.

Mọi evaluator nhận cùng tập mẫu trong từng phiên, theo thứ tự riêng được lưu khi họ lần đầu nhận danh sách. Evaluator có thể mở và chấm bất kỳ mẫu nào trên lưới Tiến độ, không cần hoàn thành nhóm mẫu trước. Khái niệm phiên chỉ dành cho admin và logic trộn mẫu, không hiển thị cho evaluator. Số phiếu chấm vẫn chỉ tính các phiếu hoàn thành. Cơ sở dữ liệu lưu mã mẫu, vị trí theo thứ tự nhập, phiên và vị trí đã cấp cho từng evaluator. Phiên đã cấp giữ nguyên. Thay đổi cấu hình áp dụng cho đợt chưa cấp hoặc đợt bổ sung, với số phiên tiếp nối lịch cũ.

## Dữ liệu, chuyển đổi và xuất

Manifest chỉ có khóa `samples`. Mỗi sample cần `sample_id` duy nhất, `target_text`, `audio_url` là `/media/...` đã upload hoặc URL HTTPS, `kind` và `model` là chuỗi không rỗng, và `duration` là thời lượng audio tính bằng giây (số JSON lớn hơn 0, tối đa 86400, có thể là số thập phân). Thay `null` trong khung mẫu bằng thời lượng thật, chẳng hạn `12.5`. Các trường bổ sung trong khung mẫu là `reference_audio_url` và `private_metadata`. Import theo giao dịch nguyên tử. File audio nhận WAV, MP3, M4A, OGG, WebM, FLAC, AAC, Opus tối đa 60 MB. JSON tối đa 4 MB mỗi yêu cầu. Kiểm tra header không bảo đảm codec phát được trên mọi trình duyệt.

Khi thêm từng mẫu trực tiếp mà chưa khai báo thời lượng, hệ thống có thể đo WAV hoặc dùng `ffprobe` cho file cục bộ. Nếu không đo được, lịch dùng ước lượng từ transcript.

Metadata mẫu xuất ra có `kind`, `model` và `kind_model`. Khi nâng cấp dữ liệu cũ, hệ thống lấy `kind` từ metadata `kind`, `kind_id`, `style_id` hoặc phân loại đã lưu, và lấy `model` từ metadata `model`, `tts_model` hoặc `model_id`. Mẫu thiếu một trong hai trường hiển thị “Chưa phân loại”. Dashboard mặc định nhóm theo `kind_model` và có các chế độ xem riêng theo `style_id`, `script_group` hoặc `style_instruction`.

Dữ liệu cũ từng phân thành Pilot/Main được gộp vào một bộ khi khởi động phiên bản này. Nội dung phiếu, bản nháp và lịch sử sửa được giữ; lịch đã cấp được nối theo thứ tự cũ của từng evaluator. Các cột giai đoạn cũ chỉ còn trong SQLite để tương thích khi nâng cấp, không nằm trong form, API xuất hay logic phân công.

Phiếu Micro/Macro có mã workflow `single_micro_macro`. Phiếu năm điểm lịch sử có mã `single` và được giữ nguyên, xuất riêng dưới `legacy_single_annotations`; chúng không tính vào tiến độ, QC hay Dashboard mới. Export hiện tại có JSONL và CSV ổn định cột; mẫu, lịch sử sửa phiếu và log thao tác cũng xuất được. Không gộp điểm 1–5 cũ với điểm 0–2 mới.

Thư mục `data/` gồm `annotations.db`, `media/`, `.server_secret`. Sao lưu cả thư mục khi máy chủ dừng. GitHub không chứa dữ liệu nghiên cứu; chuyển máy cần chuyển `data/` qua kênh tin cậy.

## Kiểm tra và giới hạn

Chạy `python -B -m unittest discover -s tests -v` (hoặc `python3` trên Linux/macOS), rồi `node tests/test_ui_shortcuts.js`. Node.js chỉ dùng cho kiểm thử. GitHub Actions chạy trên Windows, Linux và macOS. Các thống kê chỉ mang tính mô tả; cần nghiên cứu thật với người đánh giá thật để kiểm tra độ tin cậy.

Ứng dụng dành cho máy dự án hoặc LAN tin cậy. Nó không có TLS/HTTPS, khôi phục mật khẩu hoặc các biện pháp cần thiết để triển khai công khai.
