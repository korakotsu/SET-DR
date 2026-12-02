# DR in SET – รายชื่อ DR ทั้งหมดในตลาดหลักทรัพย์ฯ

หน้าเว็บแสดง DR ทุกตัวบน SET จัดกลุ่มตาม underlying asset อัปเดตอัตโนมัติทุกวันทำการ (18:37 เวลาไทย) ผ่าน GitHub Actions

## โครงสร้างไฟล์
| ไฟล์ | หน้าที่ |
|---|---|
| `index.html` | หน้าเว็บ (โหลด `data/dr-data.json` ใหม่ทุกครั้งที่เปิด/refresh) |
| `data/dr-data.json` | ข้อมูลที่หน้าเว็บใช้ (บอทอัปเดตให้เอง) |
| `data/underlying_map.csv` | ตารางจับคู่ DR → underlying, Yahoo ticker, ประเภท (แก้ด้วยมือได้) |
| `scripts/update_data.py` | script ดึงข้อมูลจาก set.or.th + Yahoo Finance |
| `.github/workflows/update-data.yml` | ตั้งเวลาให้ script รันอัตโนมัติ |

## ติดตั้ง (ครั้งเดียว)
1. GitHub → **New repository** → ตั้งชื่อ เช่น `set-dr` → เลือก **Public** → Create
2. ในหน้า repo กด **uploading an existing file** → ลากไฟล์และโฟลเดอร์ทั้งหมดที่แตก zip แล้ววาง → **Commit changes**
   - ⚠️ โฟลเดอร์ `.github` เป็นโฟลเดอร์ซ่อน: บน Windows ให้เปิด View → Show → Hidden items ก่อนลาก
3. **Settings → Pages** → Source: *Deploy from a branch* → Branch: `main` / `(root)` → Save
   - ประมาณ 1–2 นาที เว็บจะอยู่ที่ `https://<username>.github.io/set-dr/`
4. **Settings → Actions → General** → Workflow permissions → เลือก **Read and write permissions** → Save
5. แท็บ **Actions** → เลือก *Update DR data* → **Run workflow** (รันครั้งแรกด้วยมือ)

## เมื่อมี DR ใหม่
ถ้าหน้าเว็บขึ้น ⚠ "New DRs without mapping" ให้เพิ่มแถวใน `data/underlying_map.csv` (แก้บนเว็บ GitHub ได้เลย กดไอคอนดินสอ)

## ถ้ารันแล้วพัง
แท็บ Actions → เปิดรอบที่เป็น ❌ → ดาวน์โหลด artifact `debug-N` (มี log.txt, ตัวอย่าง JSON จาก SET) แล้วส่งมาให้ตรวจ
script ออกแบบให้ **ไม่เขียนทับข้อมูลเดิมด้วยค่าว่าง** ถ้าดึงไม่ได้ เว็บจะยังแสดงข้อมูลรอบก่อนหน้า
