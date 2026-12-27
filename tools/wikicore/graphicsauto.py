"""Auto по наличию графики. Никаких порогов сетки/площади."""


def pdf_auto(page,mode='auto'):
    if mode not in ('auto','all','off'):
        raise ValueError('mode: auto/all/off')
    images=len(page.get_image_info())
    significant=[]
    excluded=[]
    for drawing in page.get_drawings():
        items=drawing.get('items',[])
        rect=drawing['rect']
        # Только однозначная одиночная линейка в крайних полях или внешняя
        # прямоугольная рамка без заливки. Не исключаем сложные/неясные объекты.
        rule=False
        if len(items)==1 and drawing.get('fill') is None:
            item=items[0]
            if item[0]=='l':
                a,b=item[1:3]
                rule=(abs(a.y-b.y)<0.1 and abs(a.x-b.x)>page.rect.width*0.8
                      and (a.y<page.rect.height*0.05 or a.y>page.rect.height*0.95))
            elif item[0]=='re':
                rule=(rect.x0<=page.rect.width*0.02 and rect.y0<=page.rect.height*0.02
                      and rect.x1>=page.rect.width*0.98 and rect.y1>=page.rect.height*0.98)
        (excluded if rule else significant).append(drawing)
    return {'selected':mode=='all' or mode=='auto' and bool(images or significant),
            'images':images,'vector_objects':len(significant),'excluded_rules_frames':len(excluded),
            'mode':mode}
