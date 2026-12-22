# AI Business OS 2.49.0 — AURORA 0.9.0

إصدار موثوقية تشغيلية إضافية يحافظ على وحدات النظام السابقة ويضيف:
- فصل عامل الإشعارات المتأخرة.
- JSON structured logging ومقاييس Prometheus.
- Grafana وPrometheus عبر Compose.
- نسخ PostgreSQL احتياطية مجدولة مع تحقق بنيوي وبصمات SHA-256 وسياسة احتفاظ.
- توثيق حدود التوافر العالي والاستعادة.

لا يدعي الإصدار توافرًا عاليًا أو replication أو failover. لم يتم اختبار Docker/PostgreSQL فعليًا ضمن بيئة البناء.
