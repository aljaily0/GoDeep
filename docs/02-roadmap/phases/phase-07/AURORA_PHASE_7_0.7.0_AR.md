# AURORA 0.7.0 — PostgreSQL Everywhere

تم اعتماد PostgreSQL محركًا وحيدًا لكل النظام، بما في ذلك طابور المهام الموزع.
أزيل SQLite adapter واستبدل بـ `PostgresWorkQueue` باستخدام JSONB وUUID و
`FOR UPDATE SKIP LOCKED` وleases وإعادة المحاولة وDead Letter Queue.

لا يوجد fallback إلى SQLite. يتطلب التشغيل `DATABASE_URL` صالحًا وقاعدة PostgreSQL
متاحة. أضيف psycopg 3 للاعتماديات الأساسية.
