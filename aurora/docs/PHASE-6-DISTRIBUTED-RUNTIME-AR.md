# طبقة التنفيذ الموزع — PostgreSQL

تم تحديث التنفيذ في الإصدار 0.7.0 ليعتمد PostgreSQL حصريًا.
`aurora.distributed.PostgresWorkQueue` يستخدم JSONB وUUID وTIMESTAMPTZ
ومعاملات PostgreSQL وقفل الصفوف `FOR UPDATE SKIP LOCKED` لتوزيع المطالبات بين العمال.

التسليم at-least-once وليس exactly-once؛ يجب أن تكون الآثار الجانبية idempotent.
يتطلب `DATABASE_URL` صالحًا ومتاحًا، ويُنشئ جداول `aurora_jobs` و`aurora_dead_letters`.
