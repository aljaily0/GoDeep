> حالة الخطة: نُفذت ملفات البنية الأساسية وأدوات DR والسجلات في AURORA 1.1.0. لا تزال بوابة HA الفعلية (failover وPITR وmulti-host وRPO/RTO) غير معتمدة حتى تنفيذ الاختبارات التشغيلية المذكورة في `AURORA_PHASE_11_VALIDATION_REPORT_AR.md`. راجع دليل التنفيذ `AURORA_PHASE_11_ENTERPRISE_HA_AR.md`.

# AURORA Enterprise High Availability — المرحلة الحادية عشرة

## النطاق المستهدف
- PostgreSQL Streaming Replication مع 3 عقد (قائد + تابعان) وإدارة failover بواسطة Patroni وetcd quorum.
- HAProxy endpoint ثابت للكتابة والقراءة، مع health checks من Patroni REST API.
- Redis HA عبر Sentinel بثلاث عقد Sentinel على الأقل، أو Redis Cluster عند الحاجة إلى sharding.
- Worker replicas مستقلة، إعادة استهلاك الرسائل pending، واستراتيجية graceful shutdown.
- Service discovery وEvent Bus وCircuit Breakers من AURORA 1.0.0.
- Disaster Recovery: نسخ خارج الموقع، WAL archiving/PITR، تمارين restore، قياس RPO/RTO.
- اختبارات chaos/failure: primary loss، replica loss، Redis loss، worker kill، network partition، restore.
- مراقبة كل عقدة وworker وconsumer lag وdead letters وreplication lag وfailover events.

## بوابة قبول لا يجوز تجاوزها
لا يعلن النظام HA قبل إثبات:
1. Patroni/etcd quorum يعمل على 3 hosts/failure domains.
2. فقدان primary يؤدي إلى ترقية عقدة واحدة فقط، وHAProxy يوجه الكتابة إلى القائد الجديد.
3. لا يوجد split-brain أثناء network partition؛ توثيق fencing/STONITH أو سياسة العزل.
4. Redis Sentinel/Cluster يستعيد الخدمة مع حفظ/استعادة الرسائل حسب ضمانات التصميم.
5. اختبار استعادة PITR من backup + WAL على بيئة منفصلة.
6. تقارير RPO/RTO فعلية من اختبارات فشل، لا قيم تقديرية.

هذه الوثيقة خطة وبوابة تحقق، وليست ادعاءً بأن HA قد تم تفعيله. إعداد HA الفعلي يحتاج عدة مضيفات/أحجام تخزين وشبكات مستقلة وبيئة تشغيل لا تتوفر في بيئة بناء الحزمة.
