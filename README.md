# esxi2prox

Công cụ migrate máy ảo **ESXi → Proxmox VE** theo kiến trúc tách biệt **Control Plane** và **Data Plane**, đi kèm **Cleanup Manager** độc lập.

---

## 1. Kiến trúc hệ thống

### Control Plane (chạy trên Ubuntu Server)
- CLI điều khiển ([migrate.py](migrate.py)), thu thập thông tin đăng nhập, xác nhận thao tác từ người dùng.
- Điều phối VMware vSphere/ESXi API (`pyvmomi`) và Proxmox VE API (`proxmoxer`).
- Quản lý trạng thái job (`~/.esxi2prox/jobs/`) và manifest quyền sở hữu tài nguyên (`~/.esxi2prox/manifests/`).
- Kích hoạt, giám sát worker trên node Proxmox qua SSH (`paramiko`).
- **Tuyệt đối không relay hay lưu dữ liệu đĩa VMDK** — chỉ trao đổi lệnh, metadata, danh sách extent và tiến trình JSON.

### Data Plane (chạy trực tiếp trên node Proxmox VE)
Dữ liệu đĩa chảy **trực tiếp `ESXi → Proxmox`**, không cài bất kỳ thành phần tùy chỉnh nào lên ESXi. Hỗ trợ 2 backend tự động chọn qua `preflight`:

1. **`http_nfc` (Mặc định khi không có VDDK — hỗ trợ VM đang bật)**:
   - Tạo quiesced snapshot (`quiesce=True, memory=False`) trên ESXi rồi mở `HttpNfcLease` qua `Snapshot.ExportSnapshot()`.
   - Worker trên Proxmox ([nfc_reader.py](esxi2prox/dataplane/nfc_reader.py)) tải trực tiếp từng extent từ ESXi qua HTTPS cổng `443` (hỗ trợ `Range` để resume).
   - Phù hợp khi Broadcom không cho tải VDDK; mỗi lần chạy thực hiện chép full disk.
2. **`vddk` (Tự động dùng nếu có `libvixDiskLib.so` trên Proxmox)**:
   - Worker ([vddk_reader.py](esxi2prox/dataplane/vddk_reader.py)) đọc trực tiếp qua `nbdssl` (cổng `443` & `902`), hỗ trợ cả **Full** lẫn **CBT incremental** (`QueryChangedDiskAreas`).

Cả 2 backend đều ghi thẳng xuống Proxmox storage (`pvesm path`), kiểm tra offset/length căn lề 512 byte, đọc lại kiểm tra **SHA-256**, và lưu checkpoint tại `/var/lib/esxi2prox/checkpoints/` để resume khi gián đoạn.

---

## 2. Cài đặt

### Trên Ubuntu Control Plane
Yêu cầu Python `>= 3.10`:
```bash
pip install -e .
```
Các thư viện được cài từ [pyproject.toml](pyproject.toml): `pyvmomi`, `proxmoxer`, `requests`, `paramiko`.

### Trên Proxmox VE Data Plane
Chép mã nguồn lên node Proxmox và cài đặt (không cần thêm thư viện Python bên thứ ba):
```bash
pip install -e . --no-deps
```
- **Nếu dùng `http_nfc` (không cần VDDK)**: Chỉ cần node Proxmox kết nối được cổng `443` của ESXi.
- **Nếu muốn dùng `vddk` (tùy chọn)**: Đặt `libvixDiskLib.so` vào `/usr/lib/vmware-vix-disklib/lib64/` (hoặc `/opt/vmware-vix-disklib/lib64/`) và chạy `ldconfig`.

---

## 3. Hướng dẫn sử dụng

### Bước 1: Kiểm tra Pre-flight
Kiểm tra kết nối trực tiếp `Proxmox ↔ ESXi` và xác định backend (`vddk` hoặc `http_nfc`), dùng user/password (nếu không truyền `--esxi-password` / `--pve-password`, CLI sẽ hỏi nhập an toàn):
```bash
python migrate.py preflight \
  --esxi-host 10.0.0.10 \
  --esxi-user root \
  --pve-host 10.0.0.20 \
  --pve-user root@pam \
  --pve-node pve \
  --pve-ssh-user root
```

### Bước 2: Chạy Migrate VM (hỗ trợ cả VM đang bật)

**Chế độ Warm Cutover 3 pha (Khuyến nghị cho VM đang bật để không mất dữ liệu phát sinh):**
1. Pha 1: Bật CBT, tạo snapshot 1, copy full disk qua VDDK khi VM vẫn chạy, tự động xóa snapshot 1.
2. Pha 2: Tool tạm dừng chờ bạn tắt VM nguồn trên ESXi và gõ `yes`.
3. Pha 3: Tạo snapshot 2, dùng CBT `QueryChangedDiskAreas` chỉ copy phần block thay đổi phát sinh trong Pha 1, tự động xóa snapshot 2 và hoàn tất VM trên Proxmox.

```bash
python3 migrate.py migrate \
  --esxi-host 10.0.0.10 \
  --esxi-user root \
  --pve-host 10.0.0.20 \
  --pve-user root@pam \
  --pve-node pve \
  --pve-ssh-user root \
  --vm-name web01 \
  --target-storage local-lvm \
  --target-name web01-pve \
  --warm-cutover
```

*(Mặc định sau khi copy xong, tool **tự động xóa snapshot migration** trên ESXi; thêm `--keep-snapshot` nếu muốn giữ lại. Bỏ `--warm-cutover` nếu VM đã tắt sẵn và chỉ cần copy 1 lần.)*
Tùy chọn bổ sung:
- Bỏ `--esxi-password` và `--pve-password` nếu muốn nhập mật khẩu tương tác (hoặc đặt biến môi trường `ESXI_PASSWORD`, `PVE_PASSWORD`).
- `--target-vmid 120`: Chỉ định VMID đích trên Proxmox.
- `--vddk-libdir`: Chỉ định thư mục VDDK tùy chọn trên Proxmox.
- `--yes`: Bỏ qua bước hỏi xác nhận trước khi chạy.

### Bước 3: Kiểm tra trạng thái job
```bash
python migrate.py status
python migrate.py status --job-id <JOB_ID>
```

---

## 4. Cleanup Manager (Độc lập với Migration Engine)

Cleanup Manager chỉ xóa các tài nguyên được xác minh đúng `job_id` trong manifest và trên tag thực tế. **Không bao giờ** xóa VM nguồn, VMDK gốc, VM đích đã hoàn tất, log, hoặc recovery metadata trước khi job hoàn tất.

### Xem trước tài nguyên đủ điều kiện xóa (`--dry-run`)
```bash
python migrate.py cleanup --dry-run
python migrate.py cleanup --dry-run --mode failed
python migrate.py cleanup --dry-run --mode selective --job-id <JOB_ID>
```
Hiển thị chi tiết:
1. Snapshot VMware đủ điều kiện xóa.
2. VM và disk Proxmox chưa hoàn tất / tạm thời đủ điều kiện xóa.
3. File tạm và cache hết hạn đủ điều kiện xóa.
4. Tổng dung lượng có thể thu hồi.

### Thực thi xóa (`--execute`)
```bash
python migrate.py cleanup --execute \
  --mode failed \
  --esxi-host 10.0.0.10 \
  --esxi-user root \
  --pve-host 10.0.0.20 \
  --pve-user root@pam
```
- Yêu cầu nhập chính xác **`CONFIRM`** trước khi xóa.
- Các chế độ `--mode`:
  - `successful`: Dọn snapshot migration, file tạm, cache hết hạn của job đã hoàn tất.
  - `failed`: Dọn snapshot, VM/disk Proxmox chưa hoàn tất và file tạm của job lỗi.
  - `abandoned`: Dọn các job bị bỏ dở quá `--abandoned-hours` (mặc định `24` giờ).
  - `selective`: Dọn thủ công theo `--job-id` và/hoặc `--scope` (`source`, `target`, `local`).
- Log kiểm toán được lưu tại `~/.esxi2prox/logs/cleanup.log`.

---

## 5. Đóng gói & chạy bằng Docker Container trên Ubuntu Server

Container đóng gói toàn bộ **Control Plane** (`migrate.py`, `pyvmomi`, `proxmoxer`, `paramiko`, Cleanup Manager). Dữ liệu đĩa vẫn đi **trực tiếp `ESXi → Proxmox`** (node Proxmox vẫn cần cài `esxi2prox` theo mục 2 để chạy Data Plane worker).

### Build Docker image
```bash
docker build -t esxi2prox:latest .
```
*(Nếu muốn xuất thành 1 file `.tar` để chép sang server Ubuntu khác không có mạng build:)*
```bash
docker save -o esxi2prox.tar esxi2prox:latest
# Trên server Ubuntu đích:
docker load -i esxi2prox.tar
```

### Chạy các lệnh qua Container
Mount `~/.esxi2prox` để lưu bền vững job state, manifest và `cleanup.log`, dùng `--network host` để kết nối thẳng vào mạng nội bộ ESXi/Proxmox:

```bash
# Pre-flight
docker run --rm -it --network host -v ~/.esxi2prox:/root/.esxi2prox esxi2prox:latest \
  preflight --esxi-host 10.0.0.10 --esxi-user root --pve-host 10.0.0.20 --pve-user root@pam --pve-node pve --pve-ssh-user root

# Migrate
docker run --rm -it --network host -v ~/.esxi2prox:/root/.esxi2prox esxi2prox:latest \
  migrate --esxi-host 10.0.0.10 --esxi-user root --pve-host 10.0.0.20 --pve-user root@pam --pve-node pve --pve-ssh-user root --vm-name web01 --target-storage local-lvm

# Status & Cleanup
docker run --rm -it --network host -v ~/.esxi2prox:/root/.esxi2prox esxi2prox:latest status
docker run --rm -it --network host -v ~/.esxi2prox:/root/.esxi2prox esxi2prox:latest cleanup --dry-run
docker run --rm -it --network host -v ~/.esxi2prox:/root/.esxi2prox esxi2prox:latest \
  cleanup --execute --mode failed --esxi-host 10.0.0.10 --esxi-user root --pve-host 10.0.0.20 --pve-user root@pam
```

*(Hoặc dùng `docker compose run --rm esxi2prox <lệnh>` với [docker-compose.yml](docker-compose.yml).)*

---

## 6. Chạy Unit Test

```bash
pip install -e ".[dev]"
pytest
```
