"""Диагностика графических запросов без секретов и пересказный фильтр."""
import os
import re
import unicodedata


def safe_error(text,limit=500):
    value=text if isinstance(text,str) else ''
    # Значения секретных переменных никогда не возвращаются в диагностике.
    for name in ('ROUTERAI_API_KEY',):
        secret=os.environ.get(name)
        if secret:
            value=value.replace(secret,'[REDACTED]')
    value=re.sub(r'(?i)(bearer\s+|(?:api[_-]?key|token|authorization)\s*[=:]\s*)[^\s,;"}]+',r'\1[REDACTED]',value)
    return value[:limit]


def word_tokens(text):
    return re.findall(r'[^\W\d_]{3,}',unicodedata.normalize('NFKC',text).casefold(),re.U)


def repetition_score(description,source,n=3):
    words=word_tokens(description);base=word_tokens(source)
    grams={tuple(base[i:i+n]) for i in range(max(0,len(base)-n+1))}
    sample=[tuple(words[i:i+n]) for i in range(max(0,len(words)-n+1))]
    if not sample:
        return 0.0
    return sum(g in grams for g in sample)/len(sample)
