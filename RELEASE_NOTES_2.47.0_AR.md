# AI Business OS 2.47.0 — PostgreSQL Only

- اعتماد PostgreSQL قاعدة بيانات وحيدة لكل البيئات.
- إضافة psycopg 3 إلى الاعتماديات الأساسية.
- إزالة SQLite من إعداد الاتصال والاختبارات والطابور.
- استبدال طابور AURORA بـ PostgresWorkQueue مع `FOR UPDATE SKIP LOCKED`.
- استبدال أداة نسخ SQLite بأداة `pg_dump` و`pg_restore`.
- تحويل اختبار سلسلة الترحيلات إلى PostgreSQL عبر `TEST_DATABASE_URL`.
- لا تنفذ الحزمة نقل بيانات تلقائيًا من قواعد SQLite القديمة.
- يلزم تشغيل اختبارات التكامل على PostgreSQL حقيقي قبل الإنتاج.
