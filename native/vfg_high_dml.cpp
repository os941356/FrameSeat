// Bridge the preview's packed RGB10 buffers to the cached FGXEMA32 DirectML backend.
#define NOMINMAX
#include <windows.h>
#include <d3d11_4.h>
#include <d3d12.h>
#include <dxgi1_4.h>
#include <d3dcompiler.h>
#include <wrl/client.h>
#include <array>
#include <atomic>
#include <thread>
#include <mutex>
#include <condition_variable>
#include <memory>
#include <string>
#include <stdexcept>
#include <cstdio>
#include "nv_vfg_turbo/nv_vfg_amd_dml.h"

using Microsoft::WRL::ComPtr;

namespace {
thread_local std::string error;
void check(HRESULT hr, const char* step) {
    if (FAILED(hr)) {
        char msg[160];
        std::snprintf(msg,sizeof msg,"%s (0x%08x)",step,(unsigned)hr);
        throw std::runtime_error(msg);
    }
}

constexpr char exchangeShader[]=R"(
#ifdef PACK_TEXTURE
StructuredBuffer<uint> src:register(t0);
RWTexture2D<float4> dst:register(u0);
#else
Texture2D<float4> src:register(t0);
RWStructuredBuffer<uint> dst:register(u0);
#endif
[numthreads(16,16,1)]
void main(uint3 id:SV_DispatchThreadID) {
    uint w,h;
#ifdef PACK_TEXTURE
    dst.GetDimensions(w,h);
    if(id.x>=w || id.y>=h) return;
    uint p=src[id.y*w+id.x];
    dst[id.xy]=float4(float3(p&1023,(p>>10)&1023,(p>>20)&1023)/1023.,1);
#else
    src.GetDimensions(w,h);
    if(id.x>=w || id.y>=h) return;
    uint3 p=uint3(round(saturate(src[id.xy].rgb)*1023));
    dst[id.y*w+id.x]=p.x|(p.y<<10)|(p.z<<20)|0xc0000000;
#endif
})";

struct SharedHandle {
    HANDLE value=nullptr;
    ~SharedHandle(){if(value) CloseHandle(value);}
};

struct Bridge {
    ComPtr<ID3D11Device1> device11;
    ComPtr<ID3D11DeviceContext4> ctx;
    ComPtr<ID3D12Device> device;
    ComPtr<ID3D12CommandQueue> queue;
    ComPtr<ID3D12CommandAllocator> allocator;
    ComPtr<ID3D12GraphicsCommandList> list;
    ComPtr<ID3D12Fence> fence;
    ComPtr<ID3D11Fence> fence11;
    UINT64 sequence=0;
    std::array<ComPtr<ID3D11Buffer>,3> planes;
    ComPtr<ID3D11Buffer> scratch;
    ComPtr<ID3D11ShaderResourceView> scratchRead;
    std::array<ComPtr<ID3D11ShaderResourceView>,3> outputs;
    ComPtr<ID3D11UnorderedAccessView> scratchWrite;
    std::array<ComPtr<ID3D11UnorderedAccessView>,2> inputWrite;
    std::array<ComPtr<ID3D12Resource>,5> textures;
    ComPtr<ID3D11ComputeShader> pack,unpack;
    nv_turbo::VfgAmdDmlBackend model;
    UINT w,h;
    std::thread worker;
    std::mutex mutex;
    std::condition_variable wake;
    bool stopping=false;
    std::atomic<bool> running{false};
    std::atomic<unsigned> ready{0};
    std::string workerError;
    UINT64 batchFence=0;
    ~Bridge(){
        {std::lock_guard<std::mutex> lock(mutex);stopping=true;}
        wake.notify_one();
        if(worker.joinable()) worker.join();
    }

    void init(ID3D11Buffer** buffers, UINT width, UINT height, const wchar_t* modelFile,
              const wchar_t* runtime) {
        w=width; h=height;
        for(int i=0;i<3;++i) planes[i]=buffers[i];
        ComPtr<ID3D11Device> gpu; planes[0]->GetDevice(&gpu);
        check(gpu.As(&device11),"D3D11.1");
        ComPtr<ID3D11Device5> device5; check(gpu.As(&device5),"D3D11.4");
        ComPtr<ID3D11DeviceContext> immediate; gpu->GetImmediateContext(&immediate);
        check(immediate.As(&ctx),"D3D11 immediate context");
        ComPtr<IDXGIDevice> dxgi; check(gpu.As(&dxgi),"DXGI device");
        ComPtr<IDXGIAdapter> adapter; check(dxgi->GetAdapter(&adapter),"DXGI adapter");
        check(D3D12CreateDevice(adapter.Get(),D3D_FEATURE_LEVEL_11_0,IID_PPV_ARGS(&device)),"D3D12 device");
        D3D12_COMMAND_QUEUE_DESC q{};
        check(device->CreateCommandQueue(&q,IID_PPV_ARGS(&queue)),"DML queue");
        check(device->CreateCommandAllocator(q.Type,IID_PPV_ARGS(&allocator)),"DML allocator");
        check(device->CreateCommandList(0,q.Type,allocator.Get(),nullptr,IID_PPV_ARGS(&list)),"DML list");
        check(list->Close(),"Close initial list");
        check(device->CreateFence(0,D3D12_FENCE_FLAG_SHARED,IID_PPV_ARGS(&fence)),"Shared fence");
        SharedHandle sync;
        check(device->CreateSharedHandle(fence.Get(),nullptr,GENERIC_ALL,nullptr,&sync.value),"Export fence");
        check(device5->OpenSharedFence(sync.value,IID_PPV_ARGS(&fence11)),"Import fence");

        D3D12_HEAP_PROPERTIES heap{}; heap.Type=D3D12_HEAP_TYPE_DEFAULT;
        heap.CreationNodeMask=heap.VisibleNodeMask=1;
        D3D12_RESOURCE_DESC tex{};
        tex.Dimension=D3D12_RESOURCE_DIMENSION_TEXTURE2D;
        tex.Width=w; tex.Height=h; tex.DepthOrArraySize=tex.MipLevels=tex.SampleDesc.Count=1;
        tex.Format=DXGI_FORMAT_R10G10B10A2_UNORM;
        tex.Flags=D3D12_RESOURCE_FLAG_ALLOW_RENDER_TARGET | D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS |
                  D3D12_RESOURCE_FLAG_ALLOW_SIMULTANEOUS_ACCESS;
        for(int i=0;i<5;++i) {
            check(device->CreateCommittedResource(&heap,D3D12_HEAP_FLAG_SHARED,&tex,D3D12_RESOURCE_STATE_COMMON,
                nullptr,IID_PPV_ARGS(&textures[i])),"Allocate shared RGB10");
            SharedHandle handle;
            check(device->CreateSharedHandle(textures[i].Get(),nullptr,GENERIC_ALL,nullptr,&handle.value),"Export RGB10");
            ComPtr<ID3D11Texture2D> shared;
            check(device11->OpenSharedResource1(handle.value,IID_PPV_ARGS(&shared)),"Import RGB10");
            if(i<2) check(gpu->CreateUnorderedAccessView(shared.Get(),nullptr,&inputWrite[i]),"Input UAV");
            else check(gpu->CreateShaderResourceView(shared.Get(),nullptr,&outputs[i-2]),"Output SRV");
        }
        D3D11_BUFFER_DESC desc{};planes[0]->GetDesc(&desc);
        desc.BindFlags=D3D11_BIND_SHADER_RESOURCE|D3D11_BIND_UNORDERED_ACCESS;
        check(gpu->CreateBuffer(&desc,nullptr,&scratch),"RGB10 transfer buffer");
        check(gpu->CreateShaderResourceView(scratch.Get(),nullptr,&scratchRead),"Transfer SRV");
        check(gpu->CreateUnorderedAccessView(scratch.Get(),nullptr,&scratchWrite),"Transfer UAV");
        D3D_SHADER_MACRO defs[]={{"PACK_TEXTURE","1"},{nullptr,nullptr}};
        for(int i=0;i<2;++i) {
            ComPtr<ID3DBlob> code,details;
            check(D3DCompile(exchangeShader,sizeof(exchangeShader)-1,nullptr,i?nullptr:defs,nullptr,"main",
                "cs_5_0",D3DCOMPILE_OPTIMIZATION_LEVEL3,0,&code,&details),"Compile RGB10 transfer");
            check(gpu->CreateComputeShader(code->GetBufferPointer(),code->GetBufferSize(),nullptr,
                i?unpack.GetAddressOf():pack.GetAddressOf()),"Create RGB10 transfer shader");
        }
        nv_turbo::VfgAmdDmlConfig config;
        config.width=w;config.height=h;config.format=tex.Format;
        config.vfgDllPath=modelFile;config.dmlRuntimeDir=runtime;config.enableGpuProfile=false;
        std::string message;
        if(!model.initialize(device.Get(),queue.Get(),config,message)) throw std::runtime_error(message);
    }

    void transfer(ID3D11ComputeShader* shader,ID3D11ShaderResourceView* src,ID3D11UnorderedAccessView* dst){
        ctx->CSSetShader(shader,nullptr,0);
        ctx->CSSetShaderResources(0,1,&src);
        ctx->CSSetUnorderedAccessViews(0,1,&dst,nullptr);
        ctx->Dispatch((w+15)/16,(h+15)/16,1);
        src=nullptr;dst=nullptr;
        ctx->CSSetShaderResources(0,1,&src);
        ctx->CSSetUnorderedAccessViews(0,1,&dst,nullptr);
    }
    void generate(float t,bool newPair) {
        {std::unique_lock<std::mutex> lock(mutex);wake.wait(lock,[this]{return !running.load();});}
        if(newPair) for(int i=0;i<2;++i) {
            ctx->CopyResource(scratch.Get(),planes[i].Get());
            transfer(pack.Get(),scratchRead.Get(),inputWrite[i].Get());
        }
        check(ctx->Signal(fence11.Get(),++sequence),"Signal D3D11 producer");
        ctx->Flush();
        check(queue->Wait(fence.Get(),sequence),"Wait for RGB10 inputs");
        // Simultaneous-access textures promote from COMMON and decay at queue boundaries.
        std::string message;
        if(!model.generateSync(list.Get(),allocator.Get(),textures[0].Get(),textures[1].Get(),textures[2].Get(),
                               t,!newPair,message)) throw std::runtime_error(message);
        check(queue->Signal(fence.Get(),++sequence),"Signal DML output");
        check(ctx->Wait(fence11.Get(),sequence),"Acquire DML output");
        transfer(unpack.Get(),outputs[0].Get(),scratchWrite.Get());
        ctx->CopyResource(planes[2].Get(),scratch.Get());
    }
    bool beginFour() {
        if(running.load()) return false;
        if(!workerError.empty()) throw std::runtime_error(workerError);
        for(int i=0;i<2;++i) {
            ctx->CopyResource(scratch.Get(),planes[i].Get());
            transfer(pack.Get(),scratchRead.Get(),inputWrite[i].Get());
        }
        // One fence range per batch. Do not reuse inputs until all three outputs finish.
        batchFence=sequence+1;sequence+=4;
        check(ctx->Signal(fence11.Get(),batchFence),"Signal batch input");
        ctx->Flush();
        check(queue->Wait(fence.Get(),batchFence),"Wait for batch input");
        ready=0;
        if(!worker.joinable()) worker=std::thread([this]{runBatches();});
        {std::lock_guard<std::mutex> lock(mutex);running=true;}
        wake.notify_one();
        return true;
    }
    void runBatches() {
        for(;;) {
            {std::unique_lock<std::mutex> lock(mutex);
             wake.wait(lock,[this]{return running.load() || stopping;});
             if(stopping && !running.load()) return;}
            try {
                for(unsigned i=1;i<=3;++i) {
                    std::string message;
                    if(!model.generateSync(list.Get(),allocator.Get(),textures[0].Get(),textures[1].Get(),
                            textures[i+1].Get(),i*.25f,i>1,message)) throw std::runtime_error(message);
                    check(queue->Signal(fence.Get(),batchFence+i),"Signal generated subframe");
                    ready=i;
                }
            } catch(const std::exception& e){workerError=e.what();}
            {std::lock_guard<std::mutex> lock(mutex);running=false;}
            wake.notify_all();
        }
    }
    bool select(unsigned index) {
        if(!running.load() && !workerError.empty()) throw std::runtime_error(workerError);
        if(index<1 || index>3 || ready.load()<index || fence->GetCompletedValue()<batchFence+index) return false;
        check(ctx->Wait(fence11.Get(),batchFence+index),"Acquire cached subframe");
        transfer(unpack.Get(),outputs[index-1].Get(),scratchWrite.Get());
        ctx->CopyResource(planes[2].Get(),scratch.Get());
        return true;
    }
};
}
#define GC_API extern "C" __declspec(dllexport)
GC_API const char* gc_dml_error(){return error.c_str();}
GC_API void gc_dml_pin(ID3D11Buffer** buffers,int retain){
    for(int i=0;i<3;++i) { if(retain) buffers[i]->AddRef(); else buffers[i]->Release(); }
}
GC_API void* gc_dml_create(ID3D11Buffer** buffers,UINT w,UINT h,const wchar_t* weights,const wchar_t* runtime) {
    try{auto b=std::make_unique<Bridge>();b->init(buffers,w,h,weights,runtime);return b.release();}
    catch(const std::exception& e){error=e.what();return nullptr;}
}
GC_API int gc_dml_generate(Bridge* b,float t,int newPair) {
    try{b->generate(t,newPair!=0);return 1;}
    catch(const std::exception& e){error=e.what();return 0;}
}
GC_API int gc_dml_begin_four(Bridge* b){
    try{return b->beginFour()?1:0;}catch(const std::exception& e){error=e.what();return -1;}
}
GC_API int gc_dml_select(Bridge* b,unsigned index){
    try{return b->select(index)?1:0;}catch(const std::exception& e){error=e.what();return -1;}
}
GC_API void gc_dml_close(Bridge* b){delete b;}
