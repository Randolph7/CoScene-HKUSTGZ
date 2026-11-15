#pragma once

// The owner's portrait: "Find me" searches with it, and it is shared on the mesh as one of this
// board's built-in photos. It is generated from your own photo and kept out of Git:
//   python scripts/make_photo_asset.py me.jpg firmware/amoled216/my_photo_asset.h
#if __has_include("my_photo_asset.h")
#include "my_photo_asset.h"
#else
const uint8_t PERSONAL_REFERENCE_JPEG[] PROGMEM = {0};
constexpr size_t PERSONAL_REFERENCE_SIZE = 0;
#endif
