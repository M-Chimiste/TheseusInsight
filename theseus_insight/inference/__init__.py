# Import from external LLMFactory package
from LLMFactory import LLMModelFactory
from LLMFactory.providers import (
    AnthropicInference,
    AnthropicBedrockInference,
    OpenAIInference,
    CustomOAIInference,
    SentenceTransformerInference,
    GeminiInference,
    OllamaInference,
    OllamaEmbedInference,
    LlamacppInference,
    LMStudioInference,  # New provider
    InferenceModel
)

from .tts import *
from .embeddings import create_embedding_model, embed_query, embed_document, embed_documents

# Re-export for backward compatibility
__all__ = [
    'AnthropicInference',
    'AnthropicBedrockInference',
    'OpenAIInference',
    'CustomOAIInference',
    'SentenceTransformerInference',
    'GeminiInference',
    'OllamaInference',
    'OllamaEmbedInference',
    'LlamacppInference',
    'LMStudioInference',
    'LLMModelFactory',
    'InferenceModel'
]
__all__ += ['create_embedding_model', 'embed_query', 'embed_document', 'embed_documents']
