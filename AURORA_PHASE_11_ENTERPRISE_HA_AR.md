# AURORA 1.1.0 — المرحلة الحادية عشرة: Enterprise High Availability

## ما أُضيف في هذه المرحلة

- بنية PostgreSQL 16 بثلاث عمليات Patroni وثلاث عقد etcd (quorum) مع HAProxy يوجّه اتصالات الكتابة إلى القائد الذي يعرّفه Patroni.
- إعداد synchronous replication و`pg_rewind` وreplication slots وWAL archiving محليًا.
- بنية Redis Primary + Replica ×2 وRedis Sentinel ×3 مع ملفات Sentinel دائمة لكل عضو.
- دعم Sentinel داخل `backend/app/distributed_runtime.py` مع الإبقاء على `REDIS_URL` كمسار التوافق القديم.
- ملف Compose مستقل للبنية عالية التوافر، وملف Compose مستقل لخدمات التطبيق المتصلة ببنية HA.
- أدوات DR للنسخ المنطقي والتحقق والاستعادة والمزامنة إلى مخزن خارجي عبر rclone.
- تجميع مركزي لسجلات حاويات Docker عبر Grafana Alloy وLoki، مع مصدر بيانات Loki في Grafana.
- اختبار preflight تشغيلي، واختبار وحدة لاختيار Redis Sentinel.

## السجلات المركزية

الإصدارات المثبتة في ملف Compose: Grafana `13.4.0` وLoki `3.6.22` وGrafana Alloy `v1.22.0`.

ملف التطبيق HA يضيف Loki وGrafana Alloy ويهيئ Grafana لعرض السجلات. يعتمد Grafana Alloy على ملفات Docker JSON logs في Linux (`/var/lib/docker/containers`)؛ قد يتطلب مسارًا مختلفًا في Docker Desktop. Loki في هذا النموذج عقدة واحدة على مضيف التطبيق، لذلك هو تجميع مركزي وليس خدمة Logging عالية التوافر. طبّق تنقيح الأسرار والبيانات الحساسة قبل الإرسال، وراجع سياسة الاحتفاظ والوصول.

## حدود مهمة قبل الإنتاج

1. `docker-compose.ha.yml` هو نموذج تشغيل متعدد العمليات على Docker network واحدة. تشغيله على مضيف واحد لا يوفر تحمّل فقدان المضيف أو الرف أو مركز البيانات، ولا يثبت HA متعدد المواقع.
2. يجب توزيع عقد etcd وPatroni وRedis Sentinel على ثلاثة failure domains مستقلة على الأقل، وضبط عناوين الاتصال وTLS والجدار الناري ووسائل fencing وفق بيئتكم. لا تضع كل أعضاء quorum على مضيف واحد في الإنتاج.
3. ملف HAProxy الحالي يفحص `/primary`، لكنه لا يوفر TLS أو مصادقة إدارية أو حماية شبكة بمفرده.
4. مجلد `backups/wal-archive` مشترك محليًا بين حاويات Patroni في نموذج Compose وليس نسخة خارج الموقع. جهّز صلاحيات الكتابة للمستخدم داخل حاوية PostgreSQL، واستخدم نسخًا خارجية مستقلة. استخدم نسخًا خارجية مستقلة، واختبر الاستعادة. سكربت `sync_offsite.sh` يرفع ملفات النسخ ومجلد WAL إلى وجهة rclone؛ إعداد الوجهة ومسار WAL وتنسيق النسخ مسؤولية المشغّل.
5. `backup_ha.sh` ينشئ logical dump، و`backup_basebackup.sh` ينشئ physical base backup عبر حساب replication. يجهز `restore_pitr.sh` استعادة PITR يدوية إلى وقت محدد من WAL archive. لم تُختبر هذه السلسلة على PostgreSQL حي، ولا توجد جدولة/مزامنة PITR تلقائية مثبتة.
6. مزامنة Redis عبر Sentinel غير متزامنة؛ قد تُفقد آخر الكتابات غير المنسوخة عند الترقية. Redis هنا ناقل رسائل، وتظل PostgreSQL مصدر الحقيقة للمهام والـ outbox. لا تعتمد على Redis باعتباره مخزنًا وحيدًا للبيانات.
7. لم يُنفذ اختبار failover حي، أو partition، أو PITR، أو restore فعلي في بيئة متعددة المضيفين ضمن عملية بناء هذه الحزمة.

## إعداد وتشغيل مختبر HA

1. انسخ `.env.ha.example` إلى `.env.ha`، وأنشئ كلمات مرور مستقلة طويلة وعشوائية. لا تستخدم القيم الافتراضية أو تشارك ملف الأسرار.
2. اجعل قيم `POSTGRES_PASSWORD` و`REDIS_PASSWORD` المطابقة متاحة في ملف `.env` الجذري أيضًا؛ Compose لا يقرأ `env_file` الخاص بالخدمات لأغراض interpolation. أنشئ مجلد `backups/wal-archive` واضبط صلاحية الكتابة لهوية PostgreSQL داخل الحاوية.
3. ابدأ بنية HA:

```bash
docker compose -f docker-compose.ha.yml up -d --build
```

4. افحص Patroni وetcd وHAProxy قبل ترحيل قاعدة البيانات. عنوان HAProxy هو `localhost:5432` على المضيف.
5. شغّل خدمات التطبيق والمراقبة من ملف Compose المستقل:

```bash
docker compose -f docker-compose.app-ha.yml config
```

راجع الناتج قبل التشغيل، ثم شغّل خدمات التطبيق: `docker compose -f docker-compose.app-ha.yml up -d --build`. ملف التطبيق مستقل ولا يشغّل PostgreSQL/Redis أحاديي العقدة. لا تعتبر نجاح `config` دليلًا على نجاح failover.
6. لا تشغّل migration على قاعدة إنتاجية قبل التأكد من أن `DATABASE_URL` يشير إلى قاعدة HA الصحيحة وأخذ نسخة احتياطية.

## عمليات DR

نسخ منطقي: `backup_ha.sh`، ونسخ مادي مطلوب لاستعادة PITR: `backup_basebackup.sh` (يتطلب `pg_basebackup` وكلمة مرور حساب replication).

```bash
export DATABASE_URL='postgresql://aurora:...@localhost:5432/ai_business_os'
export BACKUP_DIR='./backups/aurora-ha'
./scripts/dr/backup_ha.sh
export PATRONI_REPLICATION_PASSWORD='same-secret-as-.env.ha'
./scripts/dr/backup_basebackup.sh
./scripts/dr/verify_backup.sh ./backups/aurora-ha/aurora-<timestamp>.dump
./scripts/dr/verify_basebackup.sh ./backups/aurora-ha/base/basebackup-<timestamp>.tar.gz
```

للاستعادة، جهّز قاعدة فارغة مخصصة على بيئة الاستعادة أولًا، ثم:

```bash
export CONFIRM_RESTORE=YES
./scripts/dr/restore_dump.sh ./backups/aurora-ha/aurora-<timestamp>.dump 'postgresql://.../aurora_recovery'
```

لاستعادة PITR على خادم/حاوية استعادة معزولة، جهّز مجلد `PGDATA` فارغًا ومجلد WAL كاملًا، ثم شغّل بصلاحية نظام التشغيل `postgres` (بعد التحقق من نسخة PostgreSQL وامتلاك الملفات):

```bash
./scripts/dr/restore_pitr.sh ./backups/aurora-ha/base/basebackup-<timestamp>.tar.gz 'YYYY-MM-DD HH:MM:SS+00' /var/lib/postgresql/recovery-data ./backups/wal-archive
```

هذه العملية تبدأ PostgreSQL مستقلًا في بيئة الاستعادة؛ لا تربطه تلقائيًا بعنقود Patroni الإنتاجي. اختبر البيانات والتطبيق ثم خطط cutover منفصلًا.

لنسخ الملفات إلى مخزن خارجي:

```bash
export DR_REMOTE='s3:your-bucket/aurora'
export BACKUP_DIR='./backups/aurora-ha'
export WAL_DIR='./backups/wal-archive'
./scripts/dr/sync_offsite.sh
```

في نموذج Compose، يشير `WAL_DIR` مباشرة إلى مجلد WAL المحلي. في النشر متعدد المضيفين، استبدل `archive_command` بآلية أرشفة إلى مخزن مشترك/كائني متاح من كل قائد، ثم تحقق من عدد الملفات والبصمات على الوجهة. لا تعتبر مجرد تنفيذ `rclone copy` دليلًا على قابلية الاستعادة.

## بوابة قبول HA الإنتاجية

- [ ] توزيع etcd/Patroni/Sentinel على مضيفين أو failure domains مستقلة.
- [ ] إثبات quorum مع فقد عقدة etcd واحدة، وعدم ترقية قائدين.
- [ ] إسقاط PostgreSQL primary وإثبات ترقية عضو واحد وتوجيه HAProxy إليه.
- [ ] اختبار فقد replica وقياس replication lag.
- [ ] إسقاط Redis primary والتحقق من انتخاب Sentinel لقائد جديد واتصال التطبيق به.
- [ ] اختبار network partition وسياسة fencing لمنع split-brain.
- [ ] إنشاء base backup وWAL archive خارج الموقع، ثم PITR إلى وقت محدد في بيئة معزولة.
- [ ] تنفيذ restore كامل وقياس RPO/RTO فعليًا.
- [ ] اختبار العمال بعد انقطاع Redis/PostgreSQL والتأكد من عدم فقدان حالة المهام في PostgreSQL.
- [ ] ضبط TLS وsecrets manager وfirewall ونسخ احتياطي لإعدادات etcd وPatroni وSentinel.

## ملاحظات التوافق

- عند عدم ضبط `REDIS_SENTINEL_NODES` يستمر التطبيق باستخدام `REDIS_URL` كما في AURORA 1.0.0.
- في وضع Sentinel، `REDIS_SENTINEL_NODES` قائمة `host:port` مفصولة بفواصل، و`REDIS_SENTINEL_MASTER` افتراضيًا `aurora-redis`، و`REDIS_PASSWORD` كلمة مرور Redis.
- يدعم العميل كلمة مرور مستقلة لـ Sentinel عبر `REDIS_SENTINEL_PASSWORD` عند تفعيل مصادقة Sentinel.
