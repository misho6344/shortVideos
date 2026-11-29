# Movie Trailer Generator — სწრაფი ვერსია

ერთი ფაილიანი პროგრამა, რომელიც ფილმისგან (ან არქივისგან) ქმნის ვერტიკალურ
ტრეილერს YouTube Shorts / TikTok / Reels ფორმატისთვის:
**1080×1920, H.264, AAC, 30 FPS, მაქსიმუმ 180 წამი**.

ავტომატურად შეარჩევს სცენებს, ჩასვამს ჟანრის შესაბამის მუსიკას და
"ბუნდოვან" ფონზე აწყობს ვერტიკალურ ვიდეოს.

---

## რა სჭირდება

1. **Python 3.11 ან უფრო ახალი** — https://www.python.org/downloads/
   (Windows-ზე დაყენებისას მონიშნე **"Add Python to PATH"**)
2. **FFmpeg** — უფასო ვიდეო ხელსაწყო, რომელსაც პროგრამა იყენებს.

---

## FFmpeg-ის დაყენება

### Windows

1. ჩამოტვირთე: https://www.gyan.dev/ffmpeg/builds/ → `ffmpeg-release-essentials.zip`
2. გახსენი არქივი, გადაიტანე საქაღალდე მაგალითად: `C:\ffmpeg\`
3. გახსენი **Start → "Environment Variables"** → **Path** → **Edit** →
   **New** → ჩაწერე `C:\ffmpeg\bin` → **OK**
4. გახსენი **ახალი** PowerShell და შეამოწმე: