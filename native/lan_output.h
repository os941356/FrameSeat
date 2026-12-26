// A separate SDR render target shares the active draw's textures and shaders.
// Staging surfaces are polled without blocking the GUI on a GPU fence.
struct LanOutput {
    static constexpr UINT width=1920,height=1080,capacity=3;
    struct Slot {
        ComPtr<ID3D11Texture2D> staging;
        double stamp=0;
        bool generated=false;
    };
    std::array<Slot,capacity> slots;
    ComPtr<ID3D11Texture2D> color;
    ComPtr<ID3D11RenderTargetView> target;
    UINT first=0,count=0;
    double requested=0;
    bool mapped=false;

    void init(ID3D11Device* device){
        D3D11_TEXTURE2D_DESC d{};
        d.Width=width; d.Height=height; d.MipLevels=d.ArraySize=d.SampleDesc.Count=1;
        d.Format=DXGI_FORMAT_B8G8R8A8_UNORM; d.BindFlags=D3D11_BIND_RENDER_TARGET;
        check(device->CreateTexture2D(&d,nullptr,&color),"LAN color buffer");
        check(device->CreateRenderTargetView(color.Get(),nullptr,&target),"LAN render target");
        d.BindFlags=0; d.Usage=D3D11_USAGE_STAGING; d.CPUAccessFlags=D3D11_CPU_ACCESS_READ;
        for(auto& slot:slots)
            check(device->CreateTexture2D(&d,nullptr,&slot.staging),"LAN readback buffer");
    }
    void submit(ID3D11DeviceContext* ctx,bool generated){
        auto& slot=slots[(first+count)%capacity];
        ctx->OMSetRenderTargets(0,nullptr,nullptr);
        ctx->CopyResource(slot.staging.Get(),color.Get());
        slot.stamp=requested; slot.generated=generated;
        ++count;
    }
    int map(ID3D11DeviceContext* ctx,void** pixels,UINT* pitch,double* stamp,int* generated){
        if(!count||mapped)return 0;
        auto& slot=slots[first];
        D3D11_MAPPED_SUBRESOURCE m{};
        auto hr=ctx->Map(slot.staging.Get(),0,D3D11_MAP_READ,D3D11_MAP_FLAG_DO_NOT_WAIT,&m);
        if(hr==DXGI_ERROR_WAS_STILL_DRAWING)return 0;
        check(hr,"Read LAN frame");
        *pixels=m.pData;*pitch=m.RowPitch;*stamp=slot.stamp;*generated=slot.generated;
        mapped=true;return 1;
    }
    void consume(ID3D11DeviceContext* ctx){
        if(!mapped)return;
        ctx->Unmap(slots[first].staging.Get(),0);
        mapped=false;first=(first+1)%capacity;--count;
    }
};
