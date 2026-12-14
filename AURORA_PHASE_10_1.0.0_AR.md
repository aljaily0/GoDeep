# AURORA 1.0.0 — Production Distributed Infrastructure

## المعمارية
- PostgreSQL هو مصدر الحقيقة لحالة المهمة، المحاولات، leases، وتوقيت إعادة المحاولة.
- Redis Streams هو وسيط توزيع الرسائل، مع Consumer Groups وXACK وXAUTOCLAIM لاستعادة الرسائل المتروكة.
- Transactional Outbox يربط إدخال المهمة في PostgreSQL بنشرها إلى Redis. قد يحدث تسليم مكرر إذا توقف العامل بعد XADD وقبل اعتماد outbox؛ لذلك الدلالة at-least-once ويجب أن تكون handlers idempotent.
- `distributed_jobs` و`distributed_outbox` تضاف عبر Alembic revision 0020.
- PostgreSQL advisory locks session-scoped لتأمين مهام leader/singleton؛ لا تستخدم قفلًا محليًا في الذاكرة.
- Event Bus عبر Redis Stream `aurora:events` مع حد تقريبي 100,000 حدث.
- CircuitBreaker عام للاتصالات الخارجية، ويجب وضعه حول كل integration بحسب سياسة retries/timeouts.
- Service discovery في Compose عبر DNS لأسماء الخدمات (`postgres`, `redis`, `backend`) بدل عناوين IP ثابتة.

## التشغيل
- أضيفت خدمة Redis 7.4 مع AOF `appendfsync everysec` وvolume دائم ومصادقة `requirepass`؛ كلمة المرور تأتي من `REDIS_PASSWORD` ويجب أن تكون عشوائية وآمنة للاستخدام في URL.
- `distributed-worker` عملية مستقلة يمكن زيادتها عبر `docker compose up -d --scale distributed-worker=3`. كما يمكن زيادة `worker`؛ PostgreSQL advisory lock يمنع تنفيذ جدولة الإشعارات كقائد من أكثر من نسخة في الوقت نفسه.
- خدمة `worker` السابقة لم تُحذف؛ تبقى لمعالجة إشعارات التأخر الحالية.
- Prometheus يراقب Redis عبر redis_exporter، ويجمع heartbeats لجميع نسخ العامل التي تستدعي register_worker_heartbeat (العامل القديم والعامل الموزع مدمجان)، إضافة إلى API metrics السابقة. يمكن لوكلاء AURORA تسجيل role خاص بهم عبر الدالة نفسها.
- لإرسال مهمة: استدعِ `app.distributed_runtime.enqueue_job(kind, payload, idempotency_key=...)` من خدمة موثوقة بعد ترحيل قاعدة البيانات.
- أنواع المهام مسموح بها عبر allowlist في `distributed_worker.handle`. حاليًا `ops.noop` فقط؛ يجب إضافة handlers فعلية قبل توجيه مهام أعمال حقيقية.

## ضمانات وحدود
- Redis ليس مصدر حالة العمل؛ PostgreSQL هو المرجع. AOF يحسن الاستمرارية لكنه ليس بديلاً عن النسخ الاحتياطي.
- التسليم at-least-once وليس exactly-once. لا بد من idempotency على مستوى الأثر التجاري، وليس فقط idempotency_key.
- advisory locks تنتهي عند فقد الاتصال بقاعدة البيانات؛ لا تمنح fencing tokens، ولذلك يجب حماية الآثار الخارجية الحساسة من stale leaders.
- Redis في Compose الحالي عقدة واحدة. لا Sentinel/Cluster/HA لRedis بعد.
- لا تزال قاعدة PostgreSQL في stack الأساسي عقدة واحدة. Enterprise HA لها overlay منفصل في المرحلة 11.
- تشغيل `distributed-worker` لا يثبت تشغيل عدة خوادم؛ التوسع الفعلي يتطلب نشر Compose/Kubernetes على hosts مستقلة وربطها بالشبكات والأسرار والمراقبة.
