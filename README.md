# AI Business OS — الإصدار 2.53.0

هذه الحزمة تطوير متتابع للنظام AI Business OS، وتحافظ على وحداته الحالية مع إضافة تحسينات تشغيلية وأمنية تدريجية. راجع سجلات الإصدارات وتقارير المراحل لمعرفة نطاق كل إصدار.

## الملفات المرجعية

- **فهرس الوثائق:** [`docs/README.md`](docs/README.md) — المعمارية، المراحل، تقارير التحقق، التشغيل، التطوير؛ والمسارات السابقة في [`docs/REORGANIZATION_MAP.md`](docs/REORGANIZATION_MAP.md). الإصدارات في [`releases/`](releases/).
- **سجل الإصدارات الموحد:** [`README_VERSION_2.46.0_AR.md`](releases/2.46.0/README_VERSION_2.46.0_AR.md)
- **خطة PostgreSQL:** [`POSTGRESQL_MIGRATION_PLAN_AR.md`](docs/01-architecture/data-architecture/POSTGRESQL_MIGRATION_PLAN_AR.md)
- **سجل الإصدار الحالي:** [`RELEASE_NOTES_2.47.0_AR.md`](releases/2.47.0/RELEASE_NOTES_2.47.0_AR.md)

## المتطلبات

- Python 3.11 أو أحدث.
- Node.js 20 أو أحدث وnpm.
- PostgreSQL 15+ إلزامي لجميع البيئات، مع psycopg 3 وإعداد `DATABASE_URL`. لا يوجد دعم SQLite.

## التثبيت على Windows

من PowerShell في مجلد المشروع: `scripts\Setup-Windows.ps1`. ينشئ بيئة Python افتراضية، ويثبت الاعتماديات، ويُنشئ ملفات البيئة عند غيابها، وينفذ فحوصات الجاهزية والترحيلات، ثم يثبت Frontend باستخدام `npm ci`.

## التشغيل

افتح نافذتين من PowerShell وشغّل:

1. `scripts\Start-Backend-Windows.ps1`
2. `scripts\Start-Frontend-Windows.ps1`

## الفحوصات

شغّل `scripts\Test-Windows.ps1` لتجميع Python وتشغيل اختبارات Backend وفحص TypeScript وبناء Frontend. ويمكن تشغيل فحص الجاهزية منفرداً من مجلد `backend` باستخدام `python check_readiness.py`.

## ملاحظات PostgreSQL

لا تعني إضافة تعريف الاتصال أو برنامج التشغيل أن ترحيل الإنتاج قد اكتمل. راجع خطة PostgreSQL ونفّذ اختبارات التكامل على قاعدة PostgreSQL فعلية قبل اعتماد الإنتاج.

## AURORA Engineering Platform

AURORA Phase 1 foundation is available in [`aurora/`](aurora/README.md). It is additive and does not replace existing AI Business OS modules. See [`AURORA_FOUNDATION_0.1.0_AR.md`](docs/02-roadmap/foundation/AURORA_FOUNDATION_0.1.0_AR.md) for implemented scope and limitations.


## AURORA — الإصدار 0.4.0

أضيفت المرحلة الرابعة Secure Execution & CI Verification إلى مجلد `aurora/` دون
استبدال وحدات AI Business OS أو حذفها. راجع `AURORA_PHASE_4_0.4.0_AR.md` و
`aurora/docs/PHASE-4-SECURE-EXECUTION.md` لنطاق التنفيذ والحدود الأمنية.


## AURORA — الإصدار 0.5.0

أضيفت المرحلة الخامسة Governed Deployment & Runtime Reliability إلى مجلد `aurora/`،
وتشمل تحكمًا مرحليًا بالإصدار، وتقييم صحة Canary، ومنطق تراجع fail-closed عبر
محولات تشغيل يهيئها المشغل. هذه الحزمة لا تنفذ نشرًا حقيقيًا بذاتها ولا تحتوي
اعتمادات أو أسرار نشر. راجع `AURORA_PHASE_5_0.5.0_AR.md` وتقرير التحقق المرفق.

## تقرير التحقق للمرحلة الخامسة

راجع `AURORA_PHASE_5_VALIDATION_REPORT_AR.md` للاطلاع على نتائج الاختبارات المنفذة
والقيود التي لم يتم التحقق منها في بيئة التنفيذ الحالية.


## اعتماد PostgreSQL حصريًا — الإصدار 0.7.0

تم اعتماد PostgreSQL لجميع بيئات النظام، وأزيل SQLite من مسارات التشغيل.
يتطلب Backend وAURORA `DATABASE_URL` صالحًا وpsycopg 3. كما يستخدم طابور AURORA
`PostgresWorkQueue` مع قفل صفوف PostgreSQL لدعم العمال المتزامنين.
راجع `POSTGRESQL_MIGRATION_PLAN_AR.md` و`AURORA_PHASE_7_0.7.0_AR.md`.


## تشغيل متكامل باستخدام Docker Compose — الإصدار 2.48.0

يوفر `docker-compose.yml` خدمات PostgreSQL ومرحلة ترحيلات منفصلة وBackend وFrontend.
ابدأ من دليل `DEPLOYMENT_PRODUCTION_AR.md`. يجب إعداد `.env` في الجذر و`backend/.env`
بأسرار قوية قبل التشغيل. لا تشغّل بيئة الإنتاج باستخدام كلمات المرور الافتراضية.


## AURORA 0.9.0 — المراقبة والموثوقية التشغيلية

أضيفت خدمة عامل منفصلة، ومقاييس Prometheus، وسجلات JSON، وGrafana، ونسخ PostgreSQL احتياطية مجدولة. راجع `AURORA_PHASE_9_0.9.0_AR.md` و`AURORA_PHASE_9_VALIDATION_REPORT_AR.md` و`RELEASE_NOTES_2.49.0_AR.md`. لا تمثل هذه الإضافات PostgreSQL HA أو failover.


## AURORA 1.0.0 — Production Distributed Infrastructure

Redis Streams + PostgreSQL durable job state/outbox, distributed workers, advisory locks, leader election, Event Bus and circuit breaker. See `AURORA_PHASE_10_1.0.0_AR.md` and `AURORA_PHASE_11_ENTERPRISE_HA_PLAN_AR.md` for the HA acceptance gate.


## AURORA 1.1.0 — Enterprise High Availability

تضيف المرحلة الحادية عشرة ملفات بنية Patroni/etcd/HAProxy لـ PostgreSQL، وRedis Sentinel، واكتشاف Redis master داخل التطبيق، وأدوات النسخ والاستعادة وتجميع السجلات عبر Loki/Grafana Alloy. ملفات Compose توفر مختبرًا متعدد العمليات على مضيف واحد ولا تثبت HA متعدد المضيفين. يجب إكمال اختبارات failover وPITR وDR على failure domains مستقلة قبل اعتماد الإنتاج. راجع `AURORA_PHASE_11_ENTERPRISE_HA_AR.md` و`AURORA_PHASE_11_VALIDATION_REPORT_AR.md`.


## AURORA 1.2.0 — Security Hardening

راجع `AURORA_PHASE_12_SECURITY_HARDENING_AR.md` واضبط `CORS_ORIGINS` و`TRUSTED_HOSTS` و`PUBLIC_BASE_URL` قبل تشغيل نشر HA.


## AURORA 1.3.0 — Identity & Access Management

تضيف المرحلة الثالثة عشرة تسجيل جلسات الدخول وإبطالها بصورة فردية، ومصادقة TOTP اختيارية مع تشفير أسرارها، ومحرك سياسات RBAC/ABAC متعدد المستأجرين مع الرفض الافتراضي، وتسجيل أحداث MFA والجلسات في سجل تدقيق الشركة. راجع `AURORA_PHASE_13_IAM_AR.md` قبل تفعيل MFA أو نشر التحديث.
