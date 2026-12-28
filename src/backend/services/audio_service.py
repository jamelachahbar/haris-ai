import os
import tempfile
import logging
from typing import Optional, Dict, Any

# Optional imports for speech functionality
try:
    import whisper  # type: ignore
    WHISPER_AVAILABLE = True
except ImportError:
    whisper = None  # type: ignore
    WHISPER_AVAILABLE = False

try:
    from pydub import AudioSegment  # type: ignore
    PYDUB_AVAILABLE = True
except ImportError:
    AudioSegment = None  # type: ignore
    PYDUB_AVAILABLE = False

try:
    import azure.cognitiveservices.speech as speechsdk  # type: ignore
    AZURE_SPEECH_AVAILABLE = True
except ImportError:
    speechsdk = None  # type: ignore
    AZURE_SPEECH_AVAILABLE = False

from core.config import get_azure_speech_key, get_azure_speech_region, get_azure_speech_endpoint, get_azure_speech_resource_id
from utils.cached_clients import get_azure_credential
import os

logger = logging.getLogger(__name__)

class AudioService:
    def __init__(self):
        """Initialize the audio service with optional dependencies."""
        self.whisper_model = None
        self.azure_speech_key = get_azure_speech_key()
        self.azure_speech_region = get_azure_speech_region()
        self.azure_speech_endpoint = get_azure_speech_endpoint()
        self.azure_speech_resource_id = get_azure_speech_resource_id()
        self.azure_credential = None
        
        # Try to get Azure credential for managed identity auth
        try:
            self.azure_credential = get_azure_credential()
            logger.info("Azure credential initialized for Speech Services")
        except Exception as e:
            logger.warning(f"Could not initialize Azure credential: {e}")
        
    def _check_whisper_available(self):
        """Check if Whisper is available."""
        if not WHISPER_AVAILABLE:
            raise Exception("Whisper is not installed. Please install with: pip install openai-whisper")
        
    def _check_pydub_available(self):
        """Check if pydub is available."""
        if not PYDUB_AVAILABLE:
            raise Exception("pydub is not installed. Please install with: pip install pydub")
            
    def _check_azure_speech_available(self):
        """Check if Azure Speech SDK is available."""
        if not AZURE_SPEECH_AVAILABLE:
            raise Exception("Azure Speech SDK is not installed. Please install with: pip install azure-cognitiveservices-speech")
        
    def _load_whisper_model(self, model_size: str = "base"):
        """Load Whisper model lazily."""
        self._check_whisper_available()
        
        if self.whisper_model is None:
            logger.info(f"Loading Whisper model: {model_size}")
            self.whisper_model = whisper.load_model(model_size)
        return self.whisper_model
    
    def _convert_audio_to_wav(self, audio_file_path: str) -> str:
        """Convert audio file to WAV format for better compatibility."""
        self._check_pydub_available()
        
        try:
            # Load audio file with pydub
            audio = AudioSegment.from_file(audio_file_path)
            
            # Convert to WAV with standard settings
            audio = audio.set_frame_rate(16000).set_channels(1)
            
            # Create temporary WAV file
            with tempfile.NamedTemporaryFile(delete=False, suffix=".wav") as temp_wav:
                audio.export(temp_wav.name, format="wav")
                return temp_wav.name
                
        except Exception as e:
            logger.error(f"Error converting audio to WAV: {str(e)}")
            raise
    
    async def transcribe_audio(self, audio_file_path: str, model_size: str = "base") -> Dict[str, Any]:
        """
        Transcribe audio file using Whisper.
        
        Args:
            audio_file_path: Path to the audio file
            model_size: Whisper model size (tiny, base, small, medium, large)
            
        Returns:
            Dictionary containing transcription and metadata
        """
        self._check_whisper_available()
        
        try:
            # Load Whisper model
            model = self._load_whisper_model(model_size)
            
            # Convert audio to WAV if needed
            wav_path = None
            try:
                if not audio_file_path.lower().endswith('.wav'):
                    wav_path = self._convert_audio_to_wav(audio_file_path)
                    transcription_path = wav_path
                else:
                    transcription_path = audio_file_path
                
                # Transcribe using Whisper
                logger.info("Starting Whisper transcription...")
                result = model.transcribe(transcription_path)
                
                return {
                    "text": result["text"].strip(),
                    "language": result.get("language", "unknown"),
                    "segments": result.get("segments", []),
                    "confidence": self._calculate_average_confidence(result.get("segments", [])),
                    "duration": self._get_audio_duration(transcription_path)
                }
                
            finally:
                # Clean up temporary WAV file
                if wav_path and os.path.exists(wav_path):
                    os.unlink(wav_path)
                    
        except Exception as e:
            logger.error(f"Error transcribing audio: {str(e)}")
            raise Exception(f"Transcription failed: {str(e)}")
    
    def _calculate_average_confidence(self, segments: list) -> float:
        """Calculate average confidence from Whisper segments."""
        if not segments:
            return 0.0
        
        total_confidence = 0.0
        total_duration = 0.0
        
        for segment in segments:
            if 'confidence' in segment and 'end' in segment and 'start' in segment:
                duration = segment['end'] - segment['start']
                total_confidence += segment['confidence'] * duration
                total_duration += duration
        
        return total_confidence / total_duration if total_duration > 0 else 0.0
    
    def _get_audio_duration(self, audio_file_path: str) -> float:
        """Get audio duration in seconds."""
        if not PYDUB_AVAILABLE:
            return 0.0
            
        try:
            audio = AudioSegment.from_file(audio_file_path)
            return len(audio) / 1000.0  # Convert milliseconds to seconds
        except Exception:
            return 0.0
    
    async def synthesize_speech(self, text: str, voice: str = "en-US-AriaNeural") -> bytes:
        """
        Synthesize speech from text using Azure Speech Services.
        
        Args:
            text: Text to synthesize
            voice: Voice name for synthesis
            
        Returns:
            Audio data as bytes
        """
        self._check_azure_speech_available()
        
        if not self.azure_speech_region:
            raise Exception("Azure Speech Services not configured. Please set AZURE_SPEECH_REGION environment variable.")
        
        try:
            # Configure speech synthesis - prefer managed identity with resource ID over API key
            if self.azure_credential and self.azure_speech_resource_id:
                # Use managed identity authentication with Azure Resource ID (production)
                # This is required when disableLocalAuth=true on the Speech resource
                logger.info("="*60)
                logger.info("🔐 Using managed identity for Speech Services (AAD token)")
                logger.info(f"📍 Region: {self.azure_speech_region}")
                logger.info(f"🆔 Resource ID: {self.azure_speech_resource_id}")
                try:
                    # Get Azure AD token
                    logger.info("🔑 Requesting Azure AD token for Cognitive Services...")
                    token = self.azure_credential.get_token("https://cognitiveservices.azure.com/.default")
                    logger.info(f"✅ Token acquired successfully")
                    logger.info(f"⏰ Token expires at: {token.expires_on}")
                    
                    # Create speech config with region (placeholder subscription required)
                    # The AAD token format requires the Azure Resource ID, not the endpoint URL
                    logger.info("🏗️ Creating SpeechConfig with region...")
                    speech_config = speechsdk.SpeechConfig(subscription="placeholder", region=self.azure_speech_region)  # type: ignore
                    logger.info("✅ SpeechConfig created with region")
                    
                    # Set authorization token with format: "aad#{azure_resource_id}#{token}"
                    # This format is required when disableLocalAuth=true
                    aad_token = f"aad#{self.azure_speech_resource_id}#{token.token}"
                    logger.info("🔐 Setting AAD authorization token...")
                    speech_config.authorization_token = aad_token
                    logger.info("✅ AAD authorization token set successfully")
                    logger.info("="*60)
                except Exception as token_error:
                    logger.error(f"❌ Failed to get/use Azure AD token: {token_error}")
                    logger.error(f"❌ Error type: {type(token_error).__name__}")
                    import traceback
                    logger.error(f"❌ Traceback: {traceback.format_exc()}")
                    raise Exception(f"Managed identity authentication failed: {token_error}")
            elif self.azure_speech_key:
                # Use API key authentication (only if local auth is enabled on resource)
                logger.info("Using API key for Speech Services")
                speech_config = speechsdk.SpeechConfig(  # type: ignore
                    subscription=self.azure_speech_key,
                    region=self.azure_speech_region
                )
            elif self.azure_credential:
                # Managed identity without resource ID - use region-based config
                logger.info("Using managed identity with region-based config (no resource ID)")
                token = self.azure_credential.get_token("https://cognitiveservices.azure.com/.default")
                speech_config = speechsdk.SpeechConfig(subscription="placeholder", region=self.azure_speech_region)  # type: ignore
                speech_config.authorization_token = token.token
            else:
                raise Exception("Azure Speech Services not configured. Set AZURE_SPEECH_RESOURCE_ID for managed identity or AZURE_SPEECH_KEY for API key auth.")
            speech_config.speech_synthesis_voice_name = voice
            speech_config.set_speech_synthesis_output_format(
                speechsdk.SpeechSynthesisOutputFormat.Audio16Khz32KBitRateMonoMp3
            )
            
            # Create synthesizer
            synthesizer = speechsdk.SpeechSynthesizer(speech_config=speech_config, audio_config=None)
            
            # Synthesize speech
            logger.info(f"Starting text-to-speech synthesis with voice: {voice}")
            result = synthesizer.speak_text_async(text).get()
            
            if result.reason == speechsdk.ResultReason.SynthesizingAudioCompleted:
                logger.info("Speech synthesis completed successfully")
                return result.audio_data
            elif result.reason == speechsdk.ResultReason.Canceled:
                cancellation = result.cancellation_details
                logger.error(f"Speech synthesis cancelled: {cancellation.reason}")
                if cancellation.reason == speechsdk.CancellationReason.Error:
                    logger.error(f"Error details: {cancellation.error_details}")
                raise Exception(f"Speech synthesis failed: {cancellation.error_details}")
            else:
                raise Exception(f"Speech synthesis failed with reason: {result.reason}")
                
        except Exception as e:
            logger.error(f"Error in speech synthesis: {str(e)}")
            raise Exception(f"Speech synthesis failed: {str(e)}")
    
    async def get_available_voices(self) -> list:
        """Get list of available voices for speech synthesis."""
        if not AZURE_SPEECH_AVAILABLE:
            # Return default voices if Azure Speech is not available
            logger.warning("Azure Speech SDK not installed")
            return [
                {"name": "en-US-AriaNeural", "gender": "Female", "locale": "en-US", "note": "Azure Speech SDK not installed"},
                {"name": "en-US-DavisNeural", "gender": "Male", "locale": "en-US", "note": "Azure Speech SDK not installed"},
            ]
        
        if not self.azure_speech_region:
            # Return default voices if Azure Speech is not configured
            logger.warning(f"Azure Speech region not configured")
            return [
                {"name": "en-US-AriaNeural", "gender": "Female", "locale": "en-US", "note": "Azure Speech not configured"},
                {"name": "en-US-DavisNeural", "gender": "Male", "locale": "en-US", "note": "Azure Speech not configured"},
            ]
        
        try:
            # Configure with managed identity (resource ID) or API key - prefer managed identity
            if self.azure_credential and self.azure_speech_resource_id:
                # Use managed identity with Azure Resource ID
                logger.info("="*60)
                logger.info("🔐 Using managed identity for voices list (AAD token)")
                logger.info(f"📍 Region: {self.azure_speech_region}")
                logger.info(f"🆔 Resource ID: {self.azure_speech_resource_id}")
                try:
                    # Get Azure AD token
                    logger.info("🔑 Requesting Azure AD token for Cognitive Services...")
                    token = self.azure_credential.get_token("https://cognitiveservices.azure.com/.default")
                    logger.info(f"✅ Token acquired successfully")
                    logger.info(f"⏰ Token expires at: {token.expires_on}")
                    
                    # Create speech config with region (placeholder subscription required)
                    logger.info("🏗️ Creating SpeechConfig with region...")
                    speech_config = speechsdk.SpeechConfig(subscription="placeholder", region=self.azure_speech_region)  # type: ignore
                    
                    # Set AAD authorization token with format: "aad#{azure_resource_id}#{token}"
                    aad_token = f"aad#{self.azure_speech_resource_id}#{token.token}"
                    logger.info("🔐 Setting AAD authorization token...")
                    speech_config.authorization_token = aad_token
                    logger.info("✅ AAD authorization token set")
                    logger.info("="*60)
                except Exception as token_error:
                    logger.error(f"❌ Failed to get/use Azure AD token: {token_error}")
                    import traceback
                    logger.error(f"❌ Traceback: {traceback.format_exc()}")
                    raise Exception(f"Managed identity authentication failed: {token_error}")
            elif self.azure_speech_key:
                # Use API key (only if local auth is enabled on resource)
                logger.info("Using API key for voices list")
                speech_config = speechsdk.SpeechConfig(  # type: ignore
                    subscription=self.azure_speech_key,
                    region=self.azure_speech_region
                )
            elif self.azure_credential:
                # Managed identity without resource ID - use region-based config
                logger.info("Using managed identity with region-based config for voices list")
                token = self.azure_credential.get_token("https://cognitiveservices.azure.com/.default")
                speech_config = speechsdk.SpeechConfig(subscription="placeholder", region=self.azure_speech_region)  # type: ignore
                speech_config.authorization_token = token.token
            else:
                logger.warning("No authentication available for Speech Services")
                return [
                    {"name": "en-US-AriaNeural", "gender": "Female", "locale": "en-US"},
                    {"name": "en-US-DavisNeural", "gender": "Male", "locale": "en-US"},
                ]
            
            synthesizer = speechsdk.SpeechSynthesizer(speech_config=speech_config, audio_config=None)  # type: ignore
            voices_result = synthesizer.get_voices_async().get()  # type: ignore
            
            if voices_result.reason == speechsdk.ResultReason.VoicesListRetrieved:  # type: ignore
                voices = []
                for voice in voices_result.voices:  # type: ignore
                    voices.append({
                        "name": voice.short_name,
                        "gender": voice.gender.name,
                        "locale": voice.locale
                    })
                logger.info(f"Successfully retrieved {len(voices)} voices from Azure Speech")
                return voices
            else:
                logger.error(f"Failed to retrieve voices list, reason: {voices_result.reason}")  # type: ignore
                return []
                
        except Exception as e:
            logger.error(f"Error retrieving voices from Azure Speech: {str(e)}", exc_info=True)
            # Return default voices as fallback
            return [
                {"name": "en-US-AriaNeural", "gender": "Female", "locale": "en-US"},
                {"name": "en-US-DavisNeural", "gender": "Male", "locale": "en-US"},
            ]

# Global audio service instance
audio_service = AudioService()