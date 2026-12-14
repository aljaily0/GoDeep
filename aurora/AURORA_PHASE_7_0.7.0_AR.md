# AURORA 0.7.0 — PostgreSQL Everywhere

تم اعتماد PostgreSQL محركًا وحيدًا لجميع بيئات AI Business OS وAURORA.
أزيل SQLite adapter واستبدل بـ `PostgresWorkQueue` باستخدام JSONB وUUID و
`FOR UPDATE SKIP LOCKED` وleases وإعادة المحاولة وDead Letter Queue.

لا يوجد fallback إلى SQLite. يتطلب التشغيل `DATABASE_URL` صالحًا وpsycopg 3.
يجب تشغيل اختبارات التكامل والترحيلات على PostgreSQL فعلي قبل الإنتاج.
لا تنفذ هذه الحزمة نقلًا تلقائيًا لبيانات SQLite القديمة.
