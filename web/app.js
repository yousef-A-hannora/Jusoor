// ملف مشترك بين كل الصفحات: استدعاءات الـ API، الشريط العلوي، تعريب بيانات القاعدة، والنصوص الآمنة.

const COUNTRIES = { EG: "مصر", SA: "السعودية", AE: "الإمارات", KW: "الكويت", Egypt: "مصر", "Saudi Arabia": "السعودية", UAE: "الإمارات", Kuwait: "الكويت" };

const BUSINESS_MODELS_AR = {
  b2b: "شركات (B2B)",
  b2c: "أفراد (B2C)",
  b2b_b2c: "شركات وأفراد (B2B/B2C)",
  wholesale: "جملة",
  retail: "تجزئة",
  manufacturer: "مصنّع",
  distributor: "موزّع",
  service: "خدمات",
  service_provider: "مقدّم خدمات",
  software: "برمجيات",
  saas: "برمجيات كخدمة (SaaS)",
  contractor: "مقاولات",
  trader: "تجارة",
  other: "أخرى",
};

const INDUSTRIES_AR = {
  "food": "الأغذية",
  "food manufacturing": "الصناعات الغذائية",
  "food & beverage": "الأغذية والمشروبات",
  "food and beverage": "الأغذية والمشروبات",
  "beverage": "المشروبات",
  "dairy": "الألبان",
  "packaging": "التعبئة والتغليف",
  "plastics": "البلاستيك",
  "plastics and packaging": "البلاستيك والتغليف",
  "plastics & packaging": "البلاستيك والتغليف",
  "industrial packaging": "التغليف الصناعي",
  "construction": "المقاولات والإنشاءات",
  "contracting": "المقاولات",
  "construction & contracting": "المقاولات والإنشاءات",
  "building materials": "مواد البناء",
  "wood": "الأخشاب",
  "wood & timber": "الأخشاب",
  "logistics": "اللوجستيات والشحن",
  "shipping": "الشحن",
  "logistics & shipping": "اللوجستيات والشحن",
  "logistics and shipping": "اللوجستيات والشحن",
  "transportation": "النقل والمواصلات",
  "it": "تقنية المعلومات",
  "it services": "خدمات تقنية المعلومات",
  "it services & software": "تقنية المعلومات والبرمجيات",
  "software": "البرمجيات",
  "technology": "التقنية",
  "cleaning": "النظافة",
  "maintenance": "الصيانة",
  "cleaning & maintenance": "النظافة والصيانة",
  "cleaning and maintenance": "النظافة والصيانة",
  "facility management": "إدارة المرافق",
  "electrical": "الكهرباء",
  "electrical equipment": "المعدات الكهربائية",
  "safety": "الأمن والسلامة",
  "security": "الأمن",
  "safety & security": "الأمن والسلامة",
  "hospitality": "الضيافة",
  "catering": "التموين الغذائي",
  "hospitality & catering": "الضيافة والتموين",
  "restaurant": "مطعم",
  "restaurants": "مطاعم",
  "cafe": "مقهى",
  "coffee shop": "مقهى",
  "bakery": "مخبز",
  "hotel": "فندق",
  "hotels": "فنادق",
  "supermarket": "سوبر ماركت",
  "grocery": "بقالة",
  "retail": "تجارة التجزئة",
  "wholesale": "تجارة الجملة",
  "manufacturing": "التصنيع",
  "factory": "مصنع",
  "industrial": "صناعي",
  "industrial machinery": "الآلات الصناعية",
  "machinery": "المعدات والآلات",
  "automotive": "السيارات",
  "hvac": "التكييف والتبريد",
  "hvac & refrigeration": "التكييف والتبريد",
  "agriculture": "الزراعة",
  "textiles": "المنسوجات",
  "textiles & garments": "المنسوجات والملابس",
  "garments": "الملابس",
  "printing": "الطباعة",
  "paper": "الورق",
  "printing & paper": "الطباعة والورق",
  "medical": "المستلزمات الطبية",
  "medical supplies": "المستلزمات الطبية",
  "medical supplies & equipment": "المستلزمات والمعدات الطبية",
  "healthcare": "الرعاية الصحية",
  "healthcare services": "الخدمات الصحية",
  "hospital": "مستشفى",
  "clinic": "عيادة",
  "pharmacy": "صيدلية",
  "pharmaceuticals": "الأدوية",
  "pharma": "الأدوية",
  "cosmetics": "مستحضرات التجميل",
  "furniture": "الأثاث",
  "furniture & interiors": "الأثاث والديكور",
  "metals": "المعادن",
  "steel": "الحديد والصلب",
  "metals & steel": "المعادن والحديد",
  "chemicals": "الكيماويات",
  "oil and gas": "النفط والغاز",
  "oil, gas & energy": "النفط والغاز والطاقة",
  "energy": "الطاقة",
  "real estate": "العقارات",
  "trading": "التجارة",
  "distribution": "التوزيع",
  "ecommerce": "التجارة الإلكترونية",
  "e-commerce": "التجارة الإلكترونية",
  "finance": "الخدمات المالية",
  "banking": "البنوك",
  "education": "التعليم",
  "education & training": "التعليم والتدريب",
  "telecom": "الاتصالات",
  "telecommunications": "الاتصالات",
  "marketing": "التسويق والإعلان",
  "professional services": "الخدمات المهنية",
  "uncategorized": "غير مصنّف",
  "other": "أخرى",
};

const ERROR_MESSAGES_AR = {
  "wrong email or password": "البريد الإلكتروني أو كلمة المرور غير صحيحة.",
  "this email already has an account": "هذا البريد الإلكتروني مسجّل بالفعل.",
  "log in again": "يُرجى تسجيل الدخول مرة أخرى.",
  "not found": "العنصر المطلوب غير موجود.",
  "database unavailable": "قاعدة البيانات غير متاحة حاليًا.",
  "invalid credentials": "بيانات الدخول غير صحيحة.",
  "email already registered": "هذا البريد الإلكتروني مسجّل بالفعل.",
  "not authenticated": "يُرجى تسجيل الدخول أولًا.",
  "ticket not found": "التذكرة غير موجودة.",
  "monthly run quota exceeded": "تم استهلاك الحد الشهري لعمليات البحث في باقتك.",
  "too many authentication attempts. try again later.": "محاولات تسجيل دخول كثيرة. يُرجى المحاولة لاحقًا.",
  "answers exceed allowed limits": "الإجابات تتجاوز الحد المسموح به.",
  "odoo connection not configured": "لم يتم إعداد الربط مع Odoo بعد.",
  "odoo connection is not configured": "لم يتم إعداد الربط مع Odoo بعد. أضف بيانات الخادم من صفحة الإعدادات.",
  "api key is required": "مفتاح API Key مطلوب عند الربط لأول مرة.",
  "invalid domain": "اسم النطاق (الدومين) غير صالح.",
  "provide at least 2 alphanumeric characters.": "أدخل حرفين على الأقل للبحث.",
  "demo rate limit exceeded (5 requests per hour).": "تم تجاوز حد التجربة المجانية (5 مرات في الساعة). سجّل حسابًا للمتابعة.",
};

function localizeError(msg) {
  if (typeof msg !== "string" || !msg.trim()) return "يُرجى التحقق من البيانات المدخلة والمحاولة مرة أخرى.";
  const key = msg.trim().toLowerCase();
  if (ERROR_MESSAGES_AR[key]) return ERROR_MESSAGES_AR[key];
  if (key.includes("country not allowed") || key.includes("countries not allowed")) return "الدولة المطلوبة غير مشمولة في باقتك الحالية.";
  if (key.includes("quota")) return "تم تجاوز الحد المسموح به في باقتك الحالية.";
  if (key.includes("rate limit")) return "تم تجاوز حد الاستخدام المؤقت. يُرجى المحاولة لاحقًا.";
  if (key.includes("https")) return "يجب أن يبدأ رابط Odoo بـ https:// لحماية بياناتك.";
  if (key.includes("private") || key.includes("local") || key.includes("global") || key.includes("internal")) return "رابط Odoo يشير إلى عنوان داخلي غير مسموح به.";
  if (key.includes("odoo authentication failed")) return "فشل تسجيل الدخول إلى Odoo. راجع اسم قاعدة البيانات والمستخدم ومفتاح API.";
  if (key.includes("odoo rpc failed")) return "تعذّر الوصول إلى خادم Odoo. تأكد من صحة الرابط وبيانات الاتصال.";
  if (key.includes("odoo")) return "تعذّر إتمام العملية مع Odoo: " + msg;
  return msg;
}

function businessModelName(raw) {
  const key = String(raw || "").trim().toLowerCase();
  return BUSINESS_MODELS_AR[key] || key.replaceAll("_", " ") || "أخرى";
}

async function api(path, options = {}) {
  const headers = { "Content-Type": "application/json" };
  if (localStorage.token) headers.Authorization = "Bearer " + localStorage.token;
  const response = await fetch(path, { ...options, headers });
  const data = await response.json().catch(() => ({}));
  if (response.status === 401 && !path.startsWith("/auth")) logOut();
  if (!response.ok) throw new Error(localizeError(data.detail));
  return data;
}

function post(path, body) {
  return api(path, { method: "POST", body: JSON.stringify(body || {}) });
}

function del(path) {
  return api(path, { method: "DELETE" });
}

function logOut() {
  delete localStorage.token;
  location.href = "login.html";
}

async function latestTicket() {
  return (await api("/tickets/latest")).ticket;
}

// بيانات الشركات تأتي من الويب: يجب تهريبها دائمًا قبل عرضها في الصفحة.
function safe(text) {
  const span = document.createElement("span");
  span.textContent = text ?? "";
  return span.innerHTML.replaceAll('"', "&quot;");
}

// تحويل مثل "amenity=restaurant" أو "Dining > Restaurant" إلى اسم عربي إن وُجد.
function industryName(raw) {
  const cleaned = (raw || "other").split(/[=>]/).pop().trim().replaceAll("_", " ");
  const key = cleaned.toLowerCase();
  if (INDUSTRIES_AR[key]) return INDUSTRIES_AR[key];
  return cleaned[0] ? cleaned[0].toUpperCase() + cleaned.slice(1) : "أخرى";
}

function badges(items) {
  return `<div class="badges">${items.map((x) => `<span class="badge" dir="auto">${safe(x)}</span>`).join("")}</div>`;
}

function showEmpty(title, text) {
  document.querySelector("#content").innerHTML =
    `<div class="card empty"><h2>${title}</h2><p>${text}</p><a class="button" href="chat.html">فتح المحادثة</a></div>`;
}

// الشريط العلوي للصفحات بعد تسجيل الدخول: <header class="top" data-app></header>
const bar = document.querySelector("[data-app]");
if (bar) {
  if (!localStorage.token) logOut();
  const pages = { "chat.html": "المحادثة", "profile.html": "ملف الشركة", "leads.html": "المطابقات", "candidates.html": "المرشحون النهائيون", "settings.html": "الإعدادات و Odoo" };
  const links = Object.entries(pages).map(([page, name]) =>
    `<a href="${page}" ${location.pathname.endsWith(page) ? 'class="here" aria-current="page"' : ""}>${name}</a>`);
  bar.innerHTML = `<div class="wrap"><a class="logo" href="/">جسور<span>.</span></a>
    <button class="button quiet small menu" aria-expanded="false">القائمة</button>
    <nav class="links">${links.join("")}<a class="button quiet small" href="#" id="log-out">تسجيل الخروج</a></nav></div>`;
  document.querySelector("#log-out").onclick = (event) => { event.preventDefault(); logOut(); };
}

const menu = document.querySelector(".menu");
if (menu) menu.onclick = () => menu.setAttribute("aria-expanded", document.querySelector(".links").classList.toggle("open"));
document.querySelectorAll(".links a").forEach((a) => a.addEventListener("click", () => document.querySelector(".links").classList.remove("open")));
