"""Square, face-centred avatars cut from agents' profile photos.

The profile photos are three-quarter-length portraits (some over 5,000 px
wide), so shrinking one into a 32 px circle shows a tiny figure, not a face.
`build_avatar` finds the face, crops a square around it and stores a small
JPEG in `UserProfile.avatar`. Face detection uses OpenCV when it is installed;
without it (or when no face is found) the crop falls back to where a face
sits in a standing portrait: centred, in the upper third.
"""
import io
import logging
import uuid

from django.core.files.base import ContentFile
from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

AVATAR_SIZE = 256           # px; cards show it at 32, so this covers retina and larger uses
FACE_TO_CROP = 2.1          # crop side as a multiple of the detected face width
DETECT_LONG_SIDE = 900      # detection runs on a downscaled copy


def _detect_face(image):
    """(x, y, w, h) of the main face in original pixels, or None."""
    try:
        import cv2
        import numpy as np
    except Exception:     # not installed, or installed but unusable: use the positional crop
        logger.warning('Avatar: OpenCV is not available, using the positional crop')
        return None
    width, height = image.size
    scale = DETECT_LONG_SIDE / max(width, height)
    small = image.resize((max(1, round(width * scale)), max(1, round(height * scale))))
    gray = cv2.cvtColor(np.array(small), cv2.COLOR_RGB2GRAY)
    cascade = cv2.CascadeClassifier(cv2.data.haarcascades + 'haarcascade_frontalface_default.xml')
    faces = cascade.detectMultiScale(gray, 1.08, 6, minSize=(40, 40))
    # A portrait's face is in the upper part of the frame; anything lower is a
    # false match (hands, lapels). Of what is left, the largest is the subject.
    faces = [f for f in faces if (f[1] + f[3] / 2) < small.size[1] * 0.6]
    if not faces:
        return None
    x, y, w, h = max(faces, key=lambda f: f[2] * f[3])
    return tuple(int(v / scale) for v in (x, y, w, h))


def face_square(image):
    """(left, top, side, detected) for the square to crop."""
    width, height = image.size
    face = _detect_face(image)
    if face:
        x, y, w, h = face
        side = w * FACE_TO_CROP
        cx, cy = x + w / 2, y + h * 0.5
    else:
        side = width * 0.5 if height >= width else height * 0.6
        cx, cy = width / 2, height * (0.3 if height >= width else 0.4)
    side = int(min(side, width, height))
    left = int(min(max(cx - side / 2, 0), width - side))
    top = int(min(max(cy - side / 2, 0), height - side))
    return left, top, side, bool(face)


def build_avatar(profile, save=True):
    """Create or replace `profile.avatar` from `profile.photo`.
    Returns 'face', 'guess' (no face found, positional crop) or None (no photo)."""
    if not profile.photo:
        if profile.avatar:
            profile.avatar.delete(save=save)
        return None
    with profile.photo.open('rb') as fh:
        image = ImageOps.exif_transpose(Image.open(fh)).convert('RGB')
    left, top, side, detected = face_square(image)
    avatar = image.crop((left, top, left + side, top + side)).resize((AVATAR_SIZE, AVATAR_SIZE), Image.LANCZOS)
    out = io.BytesIO()
    avatar.save(out, 'JPEG', quality=88)
    if profile.avatar:
        profile.avatar.delete(save=False)
    profile.avatar.save(f'{uuid.uuid4().hex}.jpg', ContentFile(out.getvalue()), save=False)
    if save:
        type(profile).objects.filter(pk=profile.pk).update(avatar=profile.avatar.name)
    return 'face' if detected else 'guess'
