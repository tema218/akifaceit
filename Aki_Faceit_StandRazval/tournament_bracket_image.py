"""Tournament graphics based on Aki Faceit's purple reference templates."""
from __future__ import annotations
import io, os, math
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont, ImageFilter
ROOT=Path(__file__).resolve().parent
TEMPLATE_DIR=ROOT/'assets'/'tournaments'/'reference_templates'

def _font(size,bold=False):
    paths=[]
    if os.name=='nt': paths += [r'C:\Windows\Fonts\arialbd.ttf' if bold else r'C:\Windows\Fonts\arial.ttf']
    paths += ['/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf' if bold else '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf','/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf' if bold else '/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf']
    for p in paths:
        try:return ImageFont.truetype(p,size)
        except:pass
    return ImageFont.load_default()
def _fit(d,text,maxw,size,bold=False):
    text=str(text or '—'); f=_font(size,bold)
    while text and d.textbbox((0,0),text,font=f)[2]>maxw:
        text=text[:-2].rstrip()+'…'
    return text,f
def _template(name):
    p=TEMPLATE_DIR/f'{name}.png'
    return Image.open(p).convert('RGBA') if p.exists() else Image.new('RGBA',(836,421),(10,2,20,255))
def _bytes(im):
    b=io.BytesIO(); im.convert('RGB').save(b,'PNG',optimize=True); return b.getvalue()
def _telegram_fallback(im,box,nickname):
    x,y,w,h=box
    # Telegram-like colored avatar, with initials; never use the logo placeholder.
    avatar=Image.new('RGB',(w,h),(94,60,184)); pix=avatar.load()
    for yy in range(h):
        for xx in range(w):
            t=(xx/w*.48+yy/h*.52); pix[xx,yy]=(int(96+60*t),int(48+30*t),int(176+55*t))
    mask=Image.new('L',(w,h),0); md=ImageDraw.Draw(mask)
    md.polygon([(18,0),(w-18,0),(w,18),(w,h-18),(w-18,h),(18,h),(0,h-18),(0,18)],fill=255)
    im.paste(avatar,(x,y),mask)
    d=ImageDraw.Draw(im); initial=(str(nickname or '?').strip()[:1] or '?').upper(); f=_font(max(45,int(h*.34)),True)
    d.text((x+w/2,y+h/2),initial,font=f,fill=(245,239,255),anchor='mm')
def _clip_avatar(im,avatar_bytes,box,polygon,nickname='Player'):
    x,y,w,h=box; mask=Image.new('L',(w,h),0); ImageDraw.Draw(mask).polygon(polygon,fill=255)
    if avatar_bytes:
        try:
            src=Image.open(io.BytesIO(avatar_bytes)).convert('RGB'); sw,sh=src.size; side=min(sw,sh)
            src=src.crop(((sw-side)//2,(sh-side)//2,(sw+side)//2,(sh+side)//2)).resize((w,h),Image.Resampling.LANCZOS)
            im.paste(src,(x,y),mask)
        except Exception: _telegram_fallback(im,box,nickname)
    else: _telegram_fallback(im,box,nickname)
    # The existing template frame is restored with a clean clipped outline on top.
    d=ImageDraw.Draw(im); pts=[(x+px,y+py) for px,py in polygon]
    d.line(pts+[pts[0]],fill=(174,72,255,255),width=3,joint='curve')
def render_mvp_image(title,nickname,avatar_bytes,stats):
    im=_template('mvp'); d=ImageDraw.Draw(im)
    patch=im.crop((345,98,485,160)).transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    mask=Image.new('L',patch.size,255).filter(ImageFilter.GaussianBlur(2))
    im.paste(patch,(78,98),mask)
    box=(87,171,230,247); poly=[(13,0),(217,0),(230,13),(230,234),(217,247),(13,247),(0,234),(0,13)]
    _clip_avatar(im,avatar_bytes,box,poly,nickname)
    d=ImageDraw.Draw(im)
    d.rectangle((370,137,785,193),fill=(5,2,14,255))
    nick,f=_fit(d,nickname,390,48,True); d.text((378,143),nick,font=f,fill=(250,244,255,255))
    rows=[('K/D',f"{int(stats.get('kills',0))/max(1,int(stats.get('deaths',0))):.2f}"),('Убийства',stats.get('kills',0)),('Ассисты',stats.get('assists',0)),('Матчи',stats.get('matches',0)),('MVP',stats.get('mvps',stats.get('mvp_count',0)))]
    value_boxes=[(700,272,780,306),(700,313,780,348),(700,355,780,389),(700,396,780,430),(700,438,780,472)]
    for (label,val),box in zip(rows,value_boxes):
        x1,y1,x2,y2=box; d.rectangle(box,fill=(5,2,14,255))
        value,f=_fit(d,val,x2-x1,24,True); d.text((x2-8,(y1+y2)//2),value,font=f,fill=(250,246,255,255),anchor='rm')
    return _bytes(im)
def render_podium_image(title,placements):
    im=_template('podium'); d=ImageDraw.Draw(im); by={int(x.get('place',0)):x for x in placements}
    # The reference's podium faces have different widths. Cover only the old baked
    # nick/prize area and place centered, uniform violet labels inside each face.
    zones={2:(70,337,268,428),1:(274,337,526,428),3:(536,337,766,428)}
    for place,box in zones.items():
        x1,y1,x2,y2=box; item=by.get(place,{}); accent={1:(255,208,74,255),2:(203,198,255,255),3:(255,163,120,255)}[place]
        # Dark translucent violet fill, not a black slab; top border glows violet.
        d.rounded_rectangle(box,radius=8,fill=(24,5,45,245),outline=(151,44,236,255),width=2)
        d.line((x1+8,y1+2,x2-8,y1+2),fill=(191,92,255,255),width=2)
        name,f=_fit(d,item.get('name','—'),x2-x1-18,22,True)
        d.text(((x1+x2)//2,y1+7),name,font=f,fill=(249,242,255,255),anchor='mt')
        prize=str(item.get('prize') or '').strip()
        if prize and prize!='—':
            prize,f=_fit(d,prize,x2-x1-18,21,True); d.text(((x1+x2)//2,y1+42),prize,font=f,fill=accent,anchor='mt')
    return _bytes(im)
def render_bracket_image(title,mode_label,matches,teams,output_path):
    im=_template('bracket'); d=ImageDraw.Draw(im)
    # Rebuild the bracket field in a balanced layout. Four columns max; no
    # score badges over names and no connector passing through a card.
    d.rectangle((30,94,806,386),fill=(7,2,19,255))
    d.polygon([(30,94),(325,94),(245,156),(30,156)],fill=(14,4,34,255))
    d.polygon([(575,94),(806,94),(806,386),(716,386)],fill=(12,3,28,255))
    d.line((42,386,794,386),fill=(130,40,220,255),width=2)
    main=[m for m in matches if str(m.get('match_kind','main'))=='main']
    rounds=max(1,max((int(m.get('round_no') or 1) for m in main),default=1))
    first=max(1,max((int(m.get('match_no') or 1) for m in main if int(m.get('round_no') or 1)==1),default=1)); slots=max(2,first*2)
    lookup={(int(m.get('round_no') or 1),int(m.get('match_no') or 1)):m for m in main}
    nodew,nodeh=205,64; left=48; right=780-nodew
    coords={}
    for r in range(1,rounds+1):
        count=max(1,slots//(2**r))
        x=left+(right-left)*(r-1)/max(1,rounds-1)
        top=112; avail=254; step=avail/count
        for n in range(1,count+1): coords[(r,n)]=(int(x),int(top+(n-.5)*step-nodeh/2))
    # Connector elbows are behind cards and use the exact vertical centers.
    for (r,n),(x,y) in coords.items():
        if r>=rounds: continue
        p=coords.get((r+1,(n+1)//2))
        if p:
            px,py=p; mid=(x+nodew+px)//2
            d.line([(x+nodew,y+nodeh//2),(mid,y+nodeh//2),(mid,py+nodeh//2),(px,py+nodeh//2)],fill=(165,48,255,255),width=3)
    for (r,n),(x,y) in coords.items():
        m=lookup.get((r,n),{}); a=teams.get(int(m.get('team_a_id')), '—') if m.get('team_a_id') else '—'; b=teams.get(int(m.get('team_b_id')), '—') if m.get('team_b_id') else '—'
        score=f"{m.get('wins_a',0)}:{m.get('wins_b',0)}" if m.get('wins_a') or m.get('wins_b') else ''
        d.rounded_rectangle((x,y,x+nodew,y+nodeh),radius=9,fill=(28,7,49,255),outline=(175,67,255,255),width=2)
        d.line((x+8,y+nodeh//2,x+nodew-8,y+nodeh//2),fill=(94,35,147,255),width=1)
        a,f=_fit(d,a,nodew-64,17,True); b,f2=_fit(d,b,nodew-64,17,False)
        d.text((x+12,y+7),a,font=f,fill=(250,235,255,255))
        d.text((x+12,y+38),b,font=f2,fill=(209,185,231,255))
        if score:
            # Score pill separated from team labels.
            pill=(x+nodew-53,y+7,x+nodew-8,y+27); d.rounded_rectangle(pill,radius=7,fill=(54,15,85,255),outline=(125,48,190,255),width=1)
            d.text(((pill[0]+pill[2])//2,(pill[1]+pill[3])//2),score,font=_font(13,True),fill=(255,220,140,255),anchor='mm')
    final=lookup.get((rounds,1),{}); wid=final.get('winner_team_id')
    if wid:
        wx,wy=coords[(rounds,1)]; d.rounded_rectangle((wx-3,wy-3,wx+nodew+3,wy+nodeh+3),radius=10,outline=(226,151,255,255),width=3)
    out=Path(output_path); out.parent.mkdir(parents=True,exist_ok=True); im.convert('RGB').save(out,'PNG',optimize=True); return str(out)
def render_results_image(title,date,prize_pool,participants,mvp):
    im=_template('results'); d=ImageDraw.Draw(im); rows=[str(date or '—'),str(prize_pool or '—'),str(participants or '—'),str(mvp or '—')]; ys=[135,181,227,273]
    for y,val in zip(ys,rows):
        d.rectangle((620,y-23,790,y+9),fill=(3,2,13,250)); val,f=_fit(d,val,142,22,True); d.text((770,y),val,font=f,fill=(249,245,255,255),anchor='ra')
    return _bytes(im)
