# AURORA 1.2.0 — المرحلة 12: Security Hardening & Supply-Chain Controls

## الهدف
تقوية حدود الثقة في واجهة API، وتشديد إعدادات الإنتاج، وإضافة فحوص أمنية آلية لسلسلة الاعتماديات والأسرار. هذه المرحلة لا تدّعي تحقيق Zero Trust كاملًا أو اعتمادًا أمنيًا رسميًا.

## التغييرات المنفذة
- Middleware لرؤوس HTTP الأمنية: `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `Permissions-Policy`, `Content-Security-Policy`, و`Cross-Origin-Resource-Policy`.
- إضافة HSTS لمدة سنة في وضع production فقط.
- تفعيل `TrustedHostMiddleware` في وضع production بقائمة `TRUSTED_HOSTS` صريحة.
- تشديد إعدادات الإنتاج: رفض wildcard في CORS وTrusted Hosts، حصر JWT في HS256/HS384/HS512، فصل `JWT_SECRET` عن `BOOTSTRAP_TOKEN`، واشتراط HTTPS في `PUBLIC_BASE_URL` غير المحلي.
- تعديل Compose الخاص بتطبيق HA ليطلب CORS origins وTrusted Hosts صراحة.
- إضافة اختبارات وحدة لرؤوس الأمان وقواعد إعدادات الإنتاج.
- إضافة GitHub Actions لفحص Python dependencies عبر pip-audit، وتبعيات الواجهة عبر npm audit، وفحص الأسرار عبر Gitleaks.

## متطلبات المشغل قبل الإنتاج
1. اضبط `CORS_ORIGINS` على قائمة أصول HTTPS الفعلية فقط.
2. اضبط `TRUSTED_HOSTS` على أسماء DNS الفعلية التي تصل إلى API، دون wildcard.
3. اضبط `PUBLIC_BASE_URL` و`NEXT_PUBLIC_API_URL` على عناوين HTTPS الفعلية.
4. استخدم أسرارًا منفصلة وعشوائية لـ `JWT_SECRET` و`BOOTSTRAP_TOKEN`، واحفظها في secret manager خارج المستودع.
5. فعّل TLS عند نقطة الدخول (Ingress/Reverse Proxy) مع شهادات موثوقة؛ HSTS لا ينشئ TLS ولا يصدر الشهادات.
6. راجع سياسة CSP إذا أضيفت واجهات أو توثيق تفاعلي؛ السياسة الحالية تسمح بتحميل الموارد من نفس المصدر فقط.
7. شغّل GitHub Actions وراجع نتائج فحص الاعتماديات والأسرار قبل الإصدار.

## حدود المرحلة
- ملفات workflow أُضيفت، لكن نتائج pip-audit وnpm audit وGitleaks تعتمد على تشغيل CI في مستودع متصل بالإنترنت.
- لم يتم إجراء DAST أو اختبار اختراق أو تدقيق يدوي شامل.
- لم يتم دمج Vault/KMS أو تدوير أسرار آلي أو mTLS بين الخدمات.
- لا تشكل هذه التغييرات شهادة امتثال أو ضمانًا بخلو النظام من الثغرات.
