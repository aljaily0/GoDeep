# Release Notes — AI Business OS 2.51.0 / AURORA 1.1.0

## المرحلة 11: Enterprise High Availability

- إضافة ملفات بنية Patroni + etcd quorum + HAProxy لـ PostgreSQL 16.
- إضافة Redis replication وSentinel بثلاثة أعضاء.
- إضافة اكتشاف Redis master عبر Sentinel مع الحفاظ على إعداد REDIS_URL القديم.
- إضافة DR scripts للنسخ المنطقي والمادي وPITR اليدوي والتحقق والاستعادة والنسخ الخارجي عبر rclone.
- إضافة تجميع مركزي لسجلات Docker عبر Grafana Alloy وLoki وربطه بـ Grafana.
- إضافة HA runbook وبوابة قبول واختبار وحدة لإعداد Sentinel.

## قيود الإصدار

- ملفات Compose تمثل مختبرًا متعدد العمليات على شبكة Docker واحدة، وليست توزيعًا متعدد المضيفين جاهزًا دون تعديل.
- لم يتم إثبات automatic failover أو split-brain protection أو PITR أو RPO/RTO في بيئة فعلية.
- لا يزال إعداد TLS وfencing والنسخ خارج الموقع وتوزيع failure domains متطلبات تشغيلية قبل الإنتاج.
