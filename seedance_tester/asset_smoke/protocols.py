"""兼容旧导入路径；三个视频引擎共用根包的渠道档案。"""
from ..channel_profiles import (
    DEFAULT_PROTOCOL, DEFAULT_REFERENCE_IMAGE, PROFILE_FIELDS, PROTOCOL_NAMES,
    PROTOCOL_REGISTRY, effective_protocol, get_protocol, is_direct_family,
    is_handle_family, normalize_protocol, protocol_catalog, valid_base_url, validate_profile,
)
