# tools.py
from services.rag_service import search_journal


def search_medical_journal(query: str) -> str:
    """
    Search the local medical knowledge base containing clinical practice guidelines,
    systematic reviews, patient education handbooks, and research articles covering:
    pulmonary diseases (COPD, asthma, chronic bronchitis, emphysema, tuberculosis,
    pneumonia, lung cancer, hemoptysis), cardiovascular risks and emergencies
    (coronary syndrome, stroke, peripheral arterial disease), cough self-care,
    smoking cessation and craving management, lung disease prevention, breathing
    exercises and pulmonary rehabilitation, and emergency first aid / basic life support.

    Args:
        query: Concise search keywords written strictly in ENGLISH medical terminology
               targeting a specific clinical aspect (translate Indonesian symptoms or
               questions into English medical terms, e.g., "pursed-lip breathing
               diaphragmatic breathing step by step technique" or "smoking cessation
               craving management four Ds behavioral strategies").
    """
    return search_journal(query)
