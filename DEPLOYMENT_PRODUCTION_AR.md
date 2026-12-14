# دليل تشغيل AI Business OS على PostgreSQL — المرحلة الثامنة

## المتطلبات
- Docker Engine وDocker Compose plugin.
- Python/Node غير مطلوبين على المضيف عند استخدام Compose.
- منفذا 3000 و8000 متاحان.
- PostgreSQL 16 يعمل داخل شبكة Compose مع volume دائم.

## التحضير
1. انسخ `.env.example` إلى `.env` في جذر المشروع.
2. عيّن `POSTGRES_PASSWORD` و`REDIS_PASSWORD` و`GRAFANA_ADMIN_PASSWORD` إلى كلمات مرور عشوائية قوية وفريدة. استخدم قيمة hex آمنة للرابط لـ `POSTGRES_PASSWORD` مثل `openssl rand -hex 32` حتى لا تكسر رموز URL في `DATABASE_URL`.
3. أنشئ `backend/.env` من `backend/.env.example`.
4. عيّن `JWT_SECRET` و`BOOTSTRAP_TOKEN` إلى قيمتين عشوائيتين منفصلتين، كل منهما 32 حرفًا على الأقل.
5. عدّل `CORS_ORIGINS` و`NEXT_PUBLIC_API_URL` حسب النطاقات الفعلية وHTTPS/reverse proxy.
6. لا تضع ملفات `.env` أو كلمات المرور في Git.

## التشغيل
من جذر المشروع:
- `docker compose config` لمراجعة التكوين بعد ضبط المتغيرات.
- `docker compose up --build -d`
- `docker compose ps`
- `docker compose logs -f postgres migrate backend frontend`

تنتظر خدمة الترحيلات جاهزية PostgreSQL، وينتظر Backend نجاح الترحيلات، وينتظر Frontend جاهزية Backend. فشل الترحيلات يمنع بدء Backend.

## الفحوصات
- Liveness: `GET /health`
- Readiness: `GET /health/ready` — يفحص اتصال قاعدة البيانات.
- Docker health checks تراقب جاهزية Backend وFrontend وPostgreSQL.

## النسخ الاحتياطي
استخدم `backend/backup_database.py` مع `pg_dump`/`pg_restore` من بيئة تملك اتصالًا آمنًا بقاعدة PostgreSQL. اختبر الاستعادة دوريًا على قاعدة منفصلة. لا تعتمد على Docker volume وحده كنسخة احتياطية.

## إيقاف الخدمات
`docker compose down` يوقف الخدمات ويحافظ على volume.
لا تستخدم `docker compose down -v` إلا إذا كنت تقصد حذف بيانات PostgreSQL نهائيًا.

## حدود وضوابط
- هذا ملف نشر Compose لعقدة واحدة، وليس إعداد High Availability.
- لا يتضمن TLS termination أو إدارة أسرار خارجية أو نسخًا احتياطيًا مجدولًا؛ استخدم reverse proxy ومخزن أسرار ونسخًا خارج المضيف قبل الإنتاج الفعلي.
- `NEXT_PUBLIC_API_URL` قيمة تُضمّن وقت بناء Frontend؛ غيّرها وأعد بناء الصورة عند تغيير عنوان API.
- لا يتم نقل بيانات SQLite القديمة تلقائيًا.


## المرحلة التاسعة: المراقبة والعامل والنسخ الاحتياطي
- افتح Grafana على `http://localhost:3001` واستخدم بيانات الدخول المحددة في `.env`.
- Prometheus يعمل داخل شبكة Compose ويجمع `/metrics` من Backend. لا تنشر `/metrics` للعامة؛ قيّد الوصول إليه في reverse proxy/firewall.
- خدمة `worker` مستقلة عن API وتعالج إشعارات المهام المتأخرة.
- خدمة `backup` تنشئ نسخة فورية عند بدء الحاوية ثم تكرر وفق الفترة المحددة. افتراضيًا كل 24 ساعة والاحتفاظ 14 يومًا.
- النسخ تحفظ في volume `postgres_backups`. انسخها دوريًا إلى تخزين خارجي منفصل ومشفّر.
- فحص الأرشيف الآلي هو فحص قائمة TOC عبر `pg_restore --list` وليس تمرين استعادة كاملًا. اختبر الاستعادة على قاعدة منفصلة يدويًا.
- غيّر كلمة مرور Grafana الافتراضية المقترحة في `.env.example` قبل التشغيل، ولا تستخدم كلمة مرور المثال.


## المرحلة العاشرة: البنية الموزعة
- Redis Streams هو وسيط الرسائل، وPostgreSQL هو مصدر الحقيقة لحالة المهام وسجل outbox.
- نفّذ migrations قبل بدء العمال؛ خدمة `migrate` في Compose تنفذ ذلك.
- يمكن زيادة العمال الموزعين باستخدام `docker compose up -d --scale distributed-worker=3`.
- استخدم أسماء الخدمات في DNS الداخلي (`postgres`, `redis`, `backend`) ولا تثبت عناوين IP للحاويات.
- يعرض Prometheus مؤشرات API وRedis وheartbeat workers على لوحة Grafana. يجب أن تسجل عمليات الوكلاء heartbeat إذا أردت ظهورها في لوحة العمال.
- التسليم at-least-once؛ يجب أن تكون معالجات المهام idempotent. لا تضف نوع مهمة جديدًا إلى الإنتاج قبل تعريف handler واختباره.
- PostgreSQL advisory locks تحمي مهام القائد ذات الاتصال الحي؛ لا تعتبرها fencing token للأنظمة الخارجية.

## Enterprise HA
الإصدار الحالي لا يفعّل PostgreSQL replication أو automatic failover أو Redis Sentinel/Cluster. راجع `AURORA_PHASE_11_ENTERPRISE_HA_PLAN_AR.md` وبوابة القبول قبل اعتماد نشر متعدد العقد.

- اضبط `REDIS_PASSWORD` في ملف `.env` بقيمة عشوائية آمنة للـ URL (مثلاً `openssl rand -hex 32`) قبل تشغيل Redis؛ لا تستخدم قيمة المثال.


## AURORA 1.1.0 — وضع High Availability

توجد بنية HA مرجعية مستقلة في `docker-compose.ha.yml` وملفات `ha/`. قبل تشغيلها، راجع `AURORA_PHASE_11_ENTERPRISE_HA_AR.md` بالكامل. نموذج Compose يشغل عدة عقد على مضيف واحد للاختبار فقط؛ انقل أعضاء etcd وPatroni وRedis Sentinel إلى failure domains مستقلة قبل أي ادعاء بتوافر المضيف أو الموقع. لا تحول اتصال الإنتاج قبل التحقق من Patroni leader وHAProxy والنسخ الاحتياطي.

يجب إنشاء `.env.ha` من `.env.ha.example` واستخدام أسرار مستقلة. قيم interpolation الخاصة بـ Compose (مثل `POSTGRES_PASSWORD` و`REDIS_PASSWORD`) يجب أن تكون أيضًا في `.env` الجذري أو متغيرات البيئة التي يقرأها Compose. لا تحفظ الأسرار في Git.
