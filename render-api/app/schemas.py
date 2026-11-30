"""Pydantic schemas for API requests and responses."""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import AliasChoices, BaseModel, Field, conlist


class SceneTimelineEntry(BaseModel):
    image: str
    duration: Optional[float] = None
    header: Optional[str] = None

    class Config:
        extra = "allow"


class Scene(BaseModel):
    title: str
    description: Optional[str] = None
    VO: str = Field(alias="VO")
    images: conlist(str, min_length=1)
    timeline: Optional[List[SceneTimelineEntry]] = None
    duration: Optional[float] = None

    class Config:
        populate_by_name = True
        extra = "allow"


class SourceFootageClip(BaseModel):
    """One creator-supplied video clip stored with a project."""

    filename: str = Field(min_length=1)
    title: Optional[str] = None
    showTitle: bool = Field(default=False)


class VideoSettings(BaseModel):
    voice: Optional[str] = None
    language: Optional[str] = Field(default=None, alias="lang")
    api: Optional[str] = Field(default=None, validation_alias=AliasChoices("api", "tts_api"))

    class Config:
        populate_by_name = True


class ProjectSpec(BaseModel):
    info: Optional[Dict[str, Any]] = None
    scenes: List[Scene] = Field(default_factory=list)
    sourceFootage: List[SourceFootageClip] = Field(default_factory=list)
    video: Optional[VideoSettings] = Field(
        default=None,
        alias="vid",
        validation_alias=AliasChoices("vid", "video"),
    )


class ProjectStateRequest(BaseModel):
    state: Dict[str, Any] = Field(default_factory=dict)


class ProviderRegistryItem(BaseModel):
    id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    kind: str = Field(default="metadata")
    requires_key: bool = False
    supports_import: bool = False
    rights_filter: Optional[str] = None
    status: str = Field(default="enabled")


class ProviderRegistryResponse(BaseModel):
    providers: List[ProviderRegistryItem] = Field(default_factory=list)


class AssetCandidate(BaseModel):
    provider: str = Field(min_length=1)
    provider_id: str = Field(min_length=1)
    title: str = ""
    creator: str = ""
    date: str = ""
    media_type: str = Field(default="image")
    thumbnail_url: Optional[str] = None
    image_url: Optional[str] = None
    source_url: Optional[str] = None
    license: str = ""
    rights_status: str = "unknown"
    attribution: str = ""
    dimensions: Dict[str, Any] = Field(default_factory=dict)
    query: Dict[str, Any] = Field(default_factory=dict)
    warnings: List[str] = Field(default_factory=list)


class AssetSearchResponse(BaseModel):
    provider: str
    query: Dict[str, Any] = Field(default_factory=dict)
    candidates: List[AssetCandidate] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)


class ExternalAssetSelection(BaseModel):
    filename: str = Field(min_length=1)
    candidate: AssetCandidate
    selected_at: Optional[str] = None
    review_status: str = "approved"


class SourceCard(BaseModel):
    provider: str = Field(min_length=1)
    provider_id: str = Field(min_length=1)
    title: str = ""
    creator: str = ""
    source_url: Optional[str] = None
    record_type: str = "metadata"
    summary: str = ""
    rights_status: str = "metadata_only"
    metadata: Dict[str, Any] = Field(default_factory=dict)
    warnings: List[str] = Field(default_factory=list)


class TitleStyle(BaseModel):
    fontFamily: Optional[str] = None
    fill: Optional[str] = None
    outline: Optional[str] = None
    fontSize: Optional[float] = None
    position: Optional[str] = None

    class Config:
        extra = "allow"


class RenderOptions(BaseModel):
    fps: int = Field(default=30, ge=1)
    minShot: float = Field(default=2.5, gt=0)
    maxShot: float = Field(default=8.0, gt=0)
    xfade: float = Field(default=0.5, ge=0.0)
    crf: int = Field(default=18, ge=0, le=51)
    preset: str = Field(default="medium")
    tts: Optional[str] = None
    ttsLanguage: Optional[str] = None
    ttsApi: Optional[str] = Field(
        default=None,
        alias="ttsApi",
        validation_alias=AliasChoices("ttsApi", "tts_api"),
    )
    voiceDir: Optional[str] = None
    music: Optional[str] = None
    ducking: bool = Field(default=False)
    titleStyle: Optional[TitleStyle] = None
    scriptureCaptionEnabled: bool = Field(default=False)
    captionsEnabled: bool = Field(default=False)
    introEnabled: bool = Field(default=False)
    introTitle: Optional[str] = None
    introBackgroundImage: Optional[str] = None
    introLeaderImage: Optional[str] = None
    introLeaderEnabled: bool = Field(default=True)
    introDuration: float = Field(default=1.0, gt=0)
    thumbnailEnabled: bool = Field(default=True)
    thumbnailStyle: Optional[Literal["black-agent-card", "first-frame"]] = None
    logoEnabled: bool = Field(default=True)
    logoImage: Optional[str] = None
    logoCorner: str = Field(default="top-right")
    logoMargin: int = Field(default=24, ge=0)

    class Config:
        extra = "allow"


class RenderRequest(BaseModel):
    outputName: str = Field(default="video.mp4")
    renderOptions: RenderOptions


class VoiceSampleRequest(BaseModel):
    text: str = Field(min_length=1, max_length=500)
    voice: str = Field(min_length=1, max_length=160)
    ttsApi: str = Field(min_length=1, max_length=64)
    language: Optional[str] = Field(default="en-US", min_length=2, max_length=32)


class BibleVideoRequest(BaseModel):
    passage: str = Field(min_length=3, max_length=120)
    themeInterpretation: str = Field(default="", max_length=2000)
    translation: str = Field(default="kjv", min_length=2, max_length=20)
    mode: str = Field(default="still", pattern="^(still|motion)$")
    visualStyle: str = Field(default="cinematic natural light", min_length=3, max_length=160)
    voice: str = Field(default="Carter", min_length=1, max_length=160)
    language: str = Field(default="en-US", min_length=2, max_length=32)
    ttsApi: str = Field(default="vibevoice-proxy", min_length=2, max_length=64)
    outputName: str = Field(default="video.mp4", min_length=5, max_length=128)
    renderOptions: RenderOptions = Field(default_factory=RenderOptions)


class SceneAnimationRequest(BaseModel):
    prompt: str = Field(default="", max_length=2000)
    cameraBehavior: Literal["locked", "slow-push", "pan-left", "pan-right"] = "locked"
    motionPlan: Optional[Dict[str, Any]] = None


class SceneAnimationPromptRequest(BaseModel):
    cameraBehavior: Literal["locked", "slow-push", "pan-left", "pan-right"] = "locked"


class SceneAnimationBatchRequest(BaseModel):
    prompts: Dict[int, str] = Field(default_factory=dict)
    cameraBehaviors: Dict[int, Literal["locked", "slow-push", "pan-left", "pan-right"]] = Field(default_factory=dict)
    motionPlans: Dict[int, Dict[str, Any]] = Field(default_factory=dict)
    includeAnimated: bool = False


class SceneMotionPlanRequest(BaseModel):
    regenerate: bool = True
    motionPlan: Optional[Dict[str, Any]] = None
    prompt: str = Field(default="", max_length=2000)


class SceneMotionPlanResponse(BaseModel):
    projectId: str
    sceneIndex: int
    motionPlan: Dict[str, Any]


class SceneAnimationPromptResponse(BaseModel):
    projectId: str
    sceneIndex: int
    prompt: str


class BibleTitleCardRequest(BaseModel):
    visualStyle: Optional[str] = Field(default=None, min_length=3, max_length=160)
    regenerateImage: bool = True
    renderVideo: bool = False


class ScriptEnhanceRequest(BaseModel):
    script: str = Field(min_length=1)
    targetSeconds: int = Field(ge=5, le=3600)
    language: str = Field(default="en-US", min_length=2, max_length=32)
    roomInfo: List[Dict[str, Any]] = Field(default_factory=list)
    scenePlan: List[Dict[str, Any]] = Field(default_factory=list)


class ScriptEnhanceResponse(BaseModel):
    script: str
    targetSeconds: int
    model: str
    sceneTexts: List[str] = Field(default_factory=list)


class LeadCardGenerateRequest(BaseModel):
    title: str = ""
    script: str = ""
    projectId: str = ""
    language: str = ""
    currentLines: List[str] = Field(default_factory=list)


class LeadCardGenerateResponse(BaseModel):
    lines: conlist(str, min_length=3, max_length=3)
    model: str
    transcript: str = ""


class HyperframesTransitionTitleRequest(BaseModel):
    outgoingTitle: str = Field(min_length=1, max_length=160)
    incomingTitle: str = Field(min_length=1, max_length=160)
    narration: str = Field(default="", max_length=1200)
    language: str = Field(default="en-US", min_length=2, max_length=32)


class HyperframesTransitionTitleResponse(BaseModel):
    title: str
    model: str


class ListingPipelineRequest(BaseModel):
    projectIds: conlist(str, min_length=1, max_length=10)


class YouTubeDescriptionRequest(BaseModel):
    title: str = ""
    script: str = ""
    currentDescription: str = ""
    roomInfo: List[Dict[str, Any]] = Field(default_factory=list)


class YouTubeDescriptionResponse(BaseModel):
    description: str
    model: str


class YouTubeUploadRequest(BaseModel):
    filename: str = Field(default="video.mp4")
    title: str = Field(min_length=1)
    description: str = ""
    tags: List[str] = Field(default_factory=list)
    categoryId: str = Field(default="22")
    privacyStatus: str = Field(default="private")
    madeForKids: bool = Field(default=False)
    profile: Literal["english", "mandarin", "animals", "garcia", "bible"] = Field(default="english")


class YouTubeUploadResponse(BaseModel):
    videoId: str
    url: str
    thumbnailApplied: bool = False
    thumbnailFilename: Optional[str] = None
    thumbnailError: Optional[str] = None


class YouTubeMetadataRequest(BaseModel):
    videoId: str = ""
    title: str = Field(min_length=1)
    description: str = ""
    tags: List[str] = Field(default_factory=list)
    categoryId: str = Field(default="22")
    privacyStatus: str = Field(default="private")
    madeForKids: bool = Field(default=False)
    profile: Literal["english", "mandarin", "animals", "garcia", "bible"] = Field(default="english")


class YouTubeMetadataResponse(BaseModel):
    videoId: str
    url: str
    updated: bool = True


class YouTubeThumbnailRequest(BaseModel):
    videoId: str = ""
    filename: str = Field(default="thumbnail.jpg")
    profile: Literal["english", "mandarin", "animals", "garcia", "bible"] = Field(default="english")


class YouTubeThumbnailResponse(BaseModel):
    videoId: str
    url: str
    thumbnailApplied: bool = True
    thumbnailFilename: str


class YouTubeAuthCompleteRequest(BaseModel):
    callbackUrl: str = Field(min_length=1)


class TikTokCaptionRequest(BaseModel):
    title: Optional[str] = Field(default=None, max_length=300)
    propertyAddress: Optional[str] = Field(default=None, max_length=500)
    originalScriptText: Optional[str] = Field(default=None, max_length=30000)
    script: Optional[str] = Field(default=None, max_length=30000)
    language: Optional[str] = Field(default=None, max_length=40)
    currentCaption: Optional[str] = Field(default=None, max_length=2200)
    filename: Optional[str] = Field(default=None, max_length=255)


class TikTokCaptionResponse(BaseModel):
    caption: str
    model: str
    language: str
    source: Literal["originalScriptText", "script", "scenes"]
    generatedBy: Literal["ollama"] = "ollama"
    provenance: Dict[str, Any] = Field(default_factory=dict)


class TikTokPublishRequest(BaseModel):
    filename: str = Field(default="video.mp4")
    caption: str = Field(min_length=1, max_length=2200)
    privacyLevel: Literal["PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR", "SELF_ONLY"]
    isAigc: Optional[bool] = None
    allowComment: Optional[bool] = None
    allowDuet: Optional[bool] = None
    allowStitch: Optional[bool] = None
    brandOrganic: Optional[bool] = None
    expectedCreatorUsername: str = Field(min_length=1)


class TikTokVariantRequest(BaseModel):
    filename: str = Field(default="video.mp4")
    captionsEnabled: Optional[bool] = None
    framingMode: Literal["fill", "fit"] = "fill"


class TikTokMediaReviewRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    isAigc: bool
    fingerprint: Dict[str, Any]


class TikTokVariantResponse(BaseModel):
    filename: str
    width: int = 1080
    height: int = 1920
    framingMode: Literal["fill", "fit"] = "fill"
    variant: Optional[Dict[str, Any]] = None


class TikTokHighlightPlanRequest(BaseModel):
    filename: str = Field(default="video.mp4", min_length=1, max_length=255)
    durationSeconds: float = Field(default=45, ge=30, le=60)


class TikTokHighlightRenderRequest(BaseModel):
    plan: Dict[str, Any]


class TikTokPublishResponse(BaseModel):
    publishId: str
    status: str
    profileUrl: Optional[str] = None
    error: Optional[str] = None


class RoomAnnotation(BaseModel):
    filename: str = Field(min_length=1)
    header: str = ""
    roomDescription: str = ""
    label: str = ""
    confidence: Optional[float] = None
    source: str = "manual"


class RoomAnnotationRequest(BaseModel):
    annotations: List[RoomAnnotation] = Field(default_factory=list)


class RoomCorrectionRequest(BaseModel):
    filename: str = Field(min_length=1)
    correctedLabel: str = Field(min_length=2, max_length=64)
