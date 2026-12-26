// Convert source P010 to display-sized SDR BGR for the browser JPEG encoder.
// Each batch writes disjoint rows. The caller owns all buffers through the join.
#include <atomic>
struct LanPixels {
    const uint16_t *y, *uv;
    unsigned yPitch, uvPitch, width, height;
    const unsigned char* table;
    unsigned char* out;
    std::atomic<unsigned> next{0};

    void rows(){
        for(unsigned start=next.fetch_add(16);start<height;start=next.fetch_add(16)){
            for(unsigned row=start;row<std::min(start+16,height);++row){
                auto luma=y+size_t(row)*yPitch;
                auto chroma=uv+size_t(row/2)*uvPitch;
                auto dst=out+size_t(row)*width*3;
                for(unsigned x=0;x<width;++x,dst+=3){
                    unsigned cx=x & ~1u;
                    unsigned index=(unsigned(luma[x]>>8)<<14) |
                                   (unsigned(chroma[cx]>>9)<<7) | (chroma[cx+1]>>9);
                    auto rgb=table+3*index;
                    dst[0]=rgb[0];dst[1]=rgb[1];dst[2]=rgb[2];
                }
            }
        }
    }
    static void CALLBACK run(PTP_CALLBACK_INSTANCE,void* data,PTP_WORK){
        static_cast<LanPixels*>(data)->rows();
    }
};

extern "C" __declspec(dllexport) int lan_p010_bgr(
    const uint16_t* y,unsigned yPitch,const uint16_t* uv,unsigned uvPitch,unsigned w,unsigned h,
    const unsigned char* table,unsigned char* out){
    if(!y||!uv||!out||!table||!w||!h||w>16384||h>16384||
       (w&1)||(h&1)||yPitch<w*2||uvPitch<w*2)return 0;
    LanPixels job{y,uv,yPitch/2,uvPitch/2,w,h,table,out};
    PTP_WORK work=CreateThreadpoolWork(LanPixels::run,&job,nullptr);
    if(work){
        for(unsigned i=0;i<3;++i) SubmitThreadpoolWork(work);
    }
    job.rows();
    if(work){
        WaitForThreadpoolWorkCallbacks(work,FALSE);
        CloseThreadpoolWork(work);
    }
    return 1;
}
