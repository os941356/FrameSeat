#pragma once
// DirectML.h declares this UUID for MSVC. MinGW uses a template specialization.
#ifdef __MINGW32__
#include <unknwn.h>
struct IDMLDevice;
__CRT_UUID_DECL(IDMLDevice,0x6dbd6437,0x96fd,0x423f,0xa9,0x8c,0xae,0x5e,0x7c,0x2a,0x57,0x3f)
#endif
