"""Atomic, deliberately limited Figma flow planning for native LinearLayout."""
import math
from figma_utils import relative_transform


class UnsupportedFlow(ValueError):
    def __init__(self, node, reason):
        self.node_id = node.get('id')
        self.reason = reason
        super().__init__(f'Node {self.node_id}: {reason}')


def is_auto_layout(node):
    return node.get('layoutMode') in ('HORIZONTAL', 'VERTICAL', 'GRID')


def sizing(node, axis):
    explicit = node.get('layoutSizing'+axis)
    if explicit is not None:
        if explicit not in ('FIXED','HUG','FILL'):
            raise UnsupportedFlow(node, 'unknown '+axis+' sizing: '+str(explicit))
        return explicit
    horizontal = node.get('layoutMode') == 'HORIZONTAL'
    primary = (axis == 'Horizontal') == horizontal
    if is_auto_layout(node):
        mode = node.get('primaryAxisSizingMode' if primary else 'counterAxisSizingMode','FIXED')
        if mode not in ('AUTO','FIXED'):
            raise UnsupportedFlow(node, 'unknown axis sizing: '+str(mode))
        return 'HUG' if mode == 'AUTO' else 'FIXED'
    if node.get('type')=='TEXT':
        auto=node.get('textAutoResize',node.get('style',{}).get('textAutoResize'))
        if auto=='WIDTH_AND_HEIGHT' or auto=='HEIGHT' and axis=='Vertical': return 'HUG'
    return 'FIXED'


def plan_island(node, parent, classify, viewport=False):
    """Either return one entirely parent-flow plan, or raise its deepest failure.

    classify(node) returns {kind, ...} from the authoritative export plan and
    explicit component map. No source names are interpreted here.
    """
    def build(current, parent_node, parent_modes=None, is_viewport=False):
        details=classify(current)
        if details['kind']=='skip': return None
        if current.get('layoutPositioning','AUTO') != 'AUTO':
            raise UnsupportedFlow(current,'absolute-positioned flow child')
        if any(current.get(k) is not None for k in ('minWidth','maxWidth','minHeight','maxHeight')):
            raise UnsupportedFlow(current,'min/max constraints')
        if current.get('layoutAlign','INHERIT') not in ('INHERIT','STRETCH'):
            raise UnsupportedFlow(current,'unsupported layoutAlign')
        if current.get('layoutGrow',0) not in (0,1):
            raise UnsupportedFlow(current,'fractional layoutGrow')
        local=current.get('localSize')
        if not local or any(not isinstance(local.get(k),(int,float)) or not math.isfinite(local[k]) or local[k]<=0 for k in ('width','height')):
            raise UnsupportedFlow(current,'missing or invalid localSize')
        transform=current.get('absoluteTransform')
        parent_transform=parent_node.get('absoluteTransform') if parent_node else None
        if not transform or not parent_transform:
            raise UnsupportedFlow(current,'missing source transform')
        try: relative=relative_transform(parent_transform,transform)
        except (ValueError,TypeError,KeyError,IndexError) as exc:
            raise UnsupportedFlow(current,'invalid source transform') from exc
        if any(abs(relative[r][c]-(1 if r==c else 0))>1e-5 for r in range(2) for c in range(2)):
            raise UnsupportedFlow(current,'rotated/scaled/skewed flow node; rotated footprint unsupported')
        modes=(sizing(current,'Horizontal'),sizing(current,'Vertical'))
        if parent_modes:
            for index in range(2):
                if modes[index]=='FILL' and parent_modes[index]=='HUG':
                    raise UnsupportedFlow(current,'HUG parent / FILL child sizing cycle')
        kind=details['kind']
        plan={**details,'node':current,'widthMode':modes[0],'heightMode':modes[1],
              'coordinateSpace':'parent-flow','width':local['width'],'height':local['height']}
        if kind=='skip': return None
        if kind=='image':
            render=current.get('absoluteRenderBounds') or current.get('absoluteBoundingBox')
            logical=current.get('absoluteBoundingBox')
            if render and logical and any(abs(render.get(k,0)-logical.get(k,0))>1e-5 for k in ('x','y','width','height')):
                raise UnsupportedFlow(current,'raster render overflow needs a separate logical flow footprint')
            return plan
        if kind=='component': return plan
        if is_auto_layout(current):
            if current['layoutMode'] not in ('HORIZONTAL','VERTICAL'):
                raise UnsupportedFlow(current,'GRID layout')
            if current.get('layoutWrap','NO_WRAP')!='NO_WRAP':
                raise UnsupportedFlow(current,'wrapped flow')
            for key in ('primaryAxisAlignItems','counterAxisAlignItems'):
                if current.get(key,'MIN') not in ('MIN','CENTER','MAX'):
                    raise UnsupportedFlow(current,'unsupported '+key+': '+str(current.get(key)))
            numbers={k:current.get(k,0) for k in ('paddingLeft','paddingTop','paddingRight','paddingBottom','itemSpacing')}
            if any(type(v) not in (int,float) or not math.isfinite(v) or v<0 for v in numbers.values()):
                raise UnsupportedFlow(current,'negative/nonfinite padding or gap')
            if current.get('counterAxisSpacing',0) not in (0,None):
                raise UnsupportedFlow(current,'counter-axis spacing')
            if current.get('counterAxisAlignContent','AUTO') not in ('AUTO',None):
                raise UnsupportedFlow(current,'counter-axis align content')
            plan.update(kind='linear',orientation=current['layoutMode'].lower(),padding=numbers,
                        primaryAlign=current.get('primaryAxisAlignItems','MIN'),crossAlign=current.get('counterAxisAlignItems','MIN'),children=[])
            child_parent_modes=('FIXED','FIXED') if is_viewport else modes
            for child in current.get('children',[]):
                if not child.get('visible',True): continue
                child_plan=build(child,current,child_parent_modes)
                if child_plan: plan['children'].append(child_plan)
            return plan
        if current.get('children') and kind not in ('image','component'):
            raise UnsupportedFlow(current,'non-flow container descendants')
        if kind not in ('text','background'):
            raise UnsupportedFlow(current,'unsupported flow leaf '+kind)
        return plan
    return build(node,parent,is_viewport=viewport)
