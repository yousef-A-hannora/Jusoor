from enum import Enum

class KeywordsEnums(Enum):
    BUSINESS_KEYWORDS = (
    "about",
    "company",
    "who-we-are",
    "products",
    "services",
    "solutions",
    "industries",
    "markets",
    "capabilities",
    "manufacturing",
    "facilities",
    "technology",
    "catalog",
    "portfolio",
    "applications",
    "contact",
    "من نحن",
    "خدماتنا",
    "منتجاتنا",
    "عن الشركة",
    "منتجاتنا",
    "الرئيسية"
    )

    EXCLUDED_KEYWORDS = (
        "privacy",
        "cookie",
        "terms",
        "login",
        "register",
        "careers",
        "jobs",
        "blog",
        "news",
        "events",
    )

    EXCLUDED_EXTENSIONS = (
        ".pdf",
        ".jpg",
        ".jpeg",
        ".png",
        ".gif",
        ".svg",
        ".zip",
        ".mp4",
        ".mp3",
        ".docx",
        ".xlsx",
    )
