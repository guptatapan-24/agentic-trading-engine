import json, secrets
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from .diagnostics import collect_gateway_diagnostics, readiness_state
from .models import GatewayCommand, GatewayEvent, GatewayOrderReference, GatewaySession
from broker.finflock.market_calendar import configured_holidays
from .modes import normalize_trading_mode
from .kite_token import credential_status, store_credential
from .services import CommandRetryNotAllowed, IdempotencyConflict, enqueue

def response(data=None, status=200, error=None, meta=None): return JsonResponse({"ok":error is None,"data":data if error is None else None,"error":error,"meta":meta or {}},status=status,safe=False)
def _auth(request):
    supplied=request.headers.get("Authorization","")
    return secrets.compare_digest(supplied, f"Bearer {settings.GATEWAY_SERVICE_TOKEN}")
def protected(fn):
    def wrapped(request,*args,**kwargs):
        if not _auth(request): return response(status=401,error={"code":"UNAUTHORIZED","message":"Valid service token required","details":{}})
        try:return fn(request,*args,**kwargs)
        except (json.JSONDecodeError,ValueError,TypeError,InvalidOperation) as exc:
            return response(status=400,error={"code":"INVALID_REQUEST","message":str(exc),"details":{}})
    return wrapped
def healthz(request):
    invalid=_method(request,"GET")
    if invalid:return invalid
    return response({"status":"alive"})
def readyz(request):
    invalid=_method(request,"GET")
    if invalid:return invalid
    diagnostics=collect_gateway_diagnostics()
    ready,state,details=readiness_state(diagnostics,settings.BROKER_ADAPTER)
    if ready:return response({"status":"ready"})
    return response(status=503,error={
        "code":"GATEWAY_NOT_READY",
        "message":"Gateway internal services are not ready",
        "details":{"status":state,"fatal":False,**details},
    })
def _payload(request):
    value=json.loads(request.body or b"{}")
    if not isinstance(value,dict):raise ValueError("Request body must be a JSON object")
    return value
def _method(request,*allowed):
    if request.method not in allowed:return response(status=405,error={"code":"METHOD_NOT_ALLOWED","message":f"{' or '.join(allowed)} required","details":{}})
    return None
def _key(request): return request.headers.get("Idempotency-Key")
def _retry(request): return request.headers.get("Idempotency-Retry", "").strip().lower() in {"1", "true", "yes"}
def _queued(request, command_type, payload):
    key=_key(request)
    if not key:return response(status=400,error={"code":"IDEMPOTENCY_KEY_REQUIRED","message":"Idempotency-Key header is required","details":{}})
    try:
        command=enqueue(command_type,payload,key,retry_failed=_retry(request))
    except IdempotencyConflict as exc:
        return response(status=409,error={"code":"IDEMPOTENCY_CONFLICT","message":str(exc),"details":{}})
    except CommandRetryNotAllowed as exc:
        return response(status=409,error={"code":"RETRY_NOT_ALLOWED","message":str(exc),"details":{}})
    return response({
        "command_id": command.pk,
        "command_type": command.command_type,
        "status": command.status,
        "retryable": command.retryable,
        "attempt_count": command.attempt_count,
        "last_error": command.last_error,
    }, 202)

@protected
def health(request):
    invalid=_method(request,"GET")
    if invalid:return invalid
    session=GatewaySession.objects.filter(pk=1).first()
    configured=normalize_trading_mode(settings.FINFLOCK_MODE)
    mode_matches=bool(session and normalize_trading_mode(session.mode)==configured)
    login=credential_status()
    login_ok=login["valid"] or settings.BROKER_ADAPTER=="mock"
    return response({"connected":bool(session and session.state=="CONNECTED" and mode_matches and login_ok),
        "kite_login":{"valid":login["valid"],"expires_at":login.get("expires_at")},
        "state":session.state if session else "DISCONNECTED",
        "reconciled":bool(session and session.reconciled and mode_matches),"mode":configured,
        "mode_matches_session":mode_matches,
        "last_callback":session.last_callback_at if session else None,
        "worker":session.connection_owner if session else "",
        "connection_generation":str(session.connection_generation) if session else "",
        "kite_simulator":bool(getattr(settings,"FINFLOCK_KITE_SIMULATOR",False)),
        "holidays":sorted(d.isoformat() for d in configured_holidays())})
@protected
def diagnostics(request):
    invalid=_method(request,"GET")
    if invalid:return invalid
    return response(collect_gateway_diagnostics())
@protected
def session(request):
    invalid=_method(request,"GET")
    if invalid:return invalid
    value=GatewaySession.objects.filter(pk=1).values().first() or {"state":"DISCONNECTED","mode":settings.FINFLOCK_MODE,"reconciled":False}
    return response(value)
@csrf_exempt
@protected
def reconnect(request):
    invalid=_method(request,"POST")
    if invalid:return invalid
    return _queued(request,"RECONNECT",{})
def _latest(event_type, default):
    event=GatewayEvent.objects.filter(event_type=event_type).order_by("-id").first(); return event.payload.get("value",default) if event else default
@protected
def accounts(request):
    invalid=_method(request,"GET")
    return invalid or response(_latest("snapshot.accounts",[]))
@protected
def account_summary(request):
    invalid=_method(request,"GET")
    return invalid or response(_latest("snapshot.account_summary",[]))
@protected
def positions(request):
    invalid=_method(request,"GET")
    return invalid or response(_latest("snapshot.positions_all",[]))
@protected
def open_orders(request):
    invalid=_method(request,"GET")
    return invalid or response(_latest("snapshot.open_orders",[]))
@protected
def completed_orders(request):
    invalid=_method(request,"GET")
    return invalid or response(_latest("snapshot.completed_orders",[]))
@protected
def order_state(request, internal_id):
    invalid=_method(request,"GET")
    if invalid:return invalid
    commands=[]
    for command in GatewayCommand.objects.filter(
            command_type__in=["PLACE_ORDER","PLACE_OPTION_ORDER","PLACE_COMBO_ORDER","MODIFY_ORDER","CANCEL_ORDER"]).order_by("id"):
        if str((command.payload or {}).get("internal_id") or "") != str(internal_id):
            continue
        commands.append({"command_id":command.pk,"command_type":command.command_type,
            "status":command.status,"result":command.result,"last_error":command.last_error,
            "retryable":command.retryable,"attempt_count":command.attempt_count,
            "completed_at":command.completed_at})
    reference=GatewayOrderReference.objects.filter(internal_id=internal_id).values(
        "internal_id","broker_order_id","permanent_id","last_status","updated_at").first()
    broker_order=None
    for row in [*_latest("snapshot.open_orders",[]),*_latest("snapshot.completed_orders",[])]:
        if str(row.get("internal_id") or "") == str(internal_id):
            broker_order=row
            break
    return response({"internal_id":internal_id,"commands":commands,"reference":reference or {},
        "broker_order":broker_order or {},
        "non_submission_established":not commands and reference is None and broker_order is None})
@protected
def executions(request):
    invalid=_method(request,"GET")
    return invalid or response(_latest("snapshot.executions",[]))
@csrf_exempt
@protected
def contract_search(request):
    invalid=_method(request,"POST")
    if invalid:return invalid
    payload=_payload(request)
    query=str(payload.get("query","")).strip()
    if len(query) < 2:
        return response(status=400,error={
            "code":"QUERY_TOO_SHORT",
            "message":"Instrument search query must contain at least 2 characters",
            "details":{"minimum_length":2},
        })
    asset_classes=payload.get("asset_classes") or []
    if not isinstance(asset_classes,list):raise ValueError("asset_classes must be an array")
    normalized=[str(value).upper() for value in asset_classes]
    if any(value not in {"STK","IND","OPT"} for value in normalized):raise ValueError("asset_classes may contain only STK, IND, and OPT")
    return _queued(request,"SEARCH_CONTRACTS",{"query":query,"asset_classes":normalized})
@csrf_exempt
@protected
def option_chain(request):
    invalid=_method(request,"POST")
    if invalid:return invalid
    payload=_payload(request)
    allowed={"underlying_conid","symbol","asset_class","exchange","currency"}
    unknown=set(payload)-allowed
    if unknown:raise ValueError(f"Unsupported option-chain fields: {', '.join(sorted(unknown))}")
    missing=[field for field in ("underlying_conid","symbol","asset_class") if payload.get(field) in (None,"")]
    if missing:raise ValueError(f"Missing fields: {', '.join(missing)}")
    if int(payload["underlying_conid"])<=0:raise ValueError("underlying_conid must be positive")
    if str(payload["asset_class"]).upper() not in {"STK","IND"}:raise ValueError("asset_class must be STK or IND")
    return _queued(request,"OPTION_CHAIN",{**payload,"underlying_conid":int(payload["underlying_conid"]),"asset_class":str(payload["asset_class"]).upper()})
@csrf_exempt
@protected
def qualify(request):
    invalid=_method(request,"POST")
    if invalid:return invalid
    payload=_payload(request)
    if not payload.get("conid") and not str(payload.get("symbol") or "").strip():raise ValueError("conid or symbol is required")
    return _queued(request,"QUALIFY",payload)
@csrf_exempt
@protected
def historical_data(request):
    invalid=_method(request,"POST")
    if invalid:return invalid
    payload=_payload(request)
    allowed={"conid","symbol","exchange","currency","bar_size","duration","what_to_show","use_rth","end_time","asset_class"}
    unknown=set(payload)-allowed
    if unknown:raise ValueError(f"Unsupported historical-data fields: {', '.join(sorted(unknown))}")
    contfut=str(payload.get("asset_class") or "").upper()=="CONTFUT"
    required=("symbol","exchange","currency","bar_size","duration","what_to_show","use_rth")+(() if contfut else ("conid",))
    missing=[key for key in required if payload.get(key) in (None,"")]
    if missing:raise ValueError(f"Missing fields: {', '.join(missing)}")
    if contfut:payload["conid"]=0
    elif int(payload["conid"]) <= 0:raise ValueError("conid must be positive")
    bar_sizes={"1 min":"1 min","1m":"1 min","5 mins":"5 mins","5m":"5 mins","15 mins":"15 mins","15m":"15 mins","1 hour":"1 hour","1h":"1 hour","1 day":"1 day","1d":"1 day"}
    bar_size=bar_sizes.get(str(payload["bar_size"]).lower())
    if not bar_size:raise ValueError("bar_size must be 1 min, 5 mins, 15 mins, 1 hour, or 1 day")
    match=re.fullmatch(r"([1-9][0-9]*)\s+([DWMY])",str(payload["duration"]).strip().upper())
    if not match:raise ValueError("duration must use bounded D, W, M, or Y units")
    amount,unit=int(match.group(1)),match.group(2)
    approximate_days=amount*({"D":1,"W":7,"M":31,"Y":366}[unit])
    if bar_size=="1 day" and approximate_days>3660:raise ValueError("daily duration cannot exceed ten years")
    if bar_size!="1 day" and approximate_days>90:raise ValueError("intraday duration cannot exceed ninety days")
    what=str(payload["what_to_show"]).upper()
    if what not in {"TRADES","ADJUSTED_LAST","OPTION_IMPLIED_VOLATILITY"}:raise ValueError("what_to_show must be TRADES, ADJUSTED_LAST or OPTION_IMPLIED_VOLATILITY")
    if not isinstance(payload["use_rth"],bool):raise ValueError("use_rth must be a boolean")
    if payload.get("end_time"):
        datetime.fromisoformat(str(payload["end_time"]).replace("Z","+00:00"))
    normalized={**payload,"conid":int(payload["conid"]),"bar_size":bar_size,"duration":f"{amount} {unit}",
                "what_to_show":what}
    return _queued(request,"REQUEST_HISTORICAL_DATA",normalized)

@csrf_exempt
@protected
def historical_schedule(request):
    invalid=_method(request,"POST")
    if invalid:return invalid
    payload=_payload(request)
    allowed={"conid","symbol","exchange","currency","days","use_rth","end_time"}
    unknown=set(payload)-allowed
    if unknown:raise ValueError(f"Unsupported historical-schedule fields: {', '.join(sorted(unknown))}")
    required=("conid","symbol","exchange","currency","days","use_rth")
    missing=[key for key in required if payload.get(key) in (None,"")]
    if missing:raise ValueError(f"Missing fields: {', '.join(missing)}")
    days=int(payload["days"])
    if int(payload["conid"])<=0 or not 1<=days<=365:raise ValueError("conid and days are out of range")
    if not isinstance(payload["use_rth"],bool):raise ValueError("use_rth must be a boolean")
    normalized={**payload,"conid":int(payload["conid"]),"days":days}
    return _queued(request,"REQUEST_HISTORICAL_SCHEDULE",normalized)
@csrf_exempt
@protected
def market_subscription(request, action=None):
    invalid=_method(request,"POST")
    if invalid:return invalid
    payload=_payload(request)
    required=("subscription_key",) if action=="cancel" else ("subscription_key","instrument_id","conid","symbol","timeframe")
    missing=[key for key in required if payload.get(key) in (None,"")]
    if missing:return response(status=400,error={"code":"INVALID_SUBSCRIPTION","message":f"Missing fields: {','.join(missing)}","details":{}})
    return _queued(request,"CANCEL_MARKET_DATA" if action=="cancel" else "SUBSCRIBE_MARKET_DATA",payload)
@csrf_exempt
@protected
def orders(request, internal_id=None):
    invalid=_method(request,"PATCH" if internal_id else "POST")
    if invalid:return invalid
    payload=_payload(request)
    if internal_id: payload["internal_id"]=internal_id
    allowed={"internal_id","account","symbol","local_symbol","conid","asset_class","exchange","primary_exchange","currency","side","quantity",
        "order_type","limit_price","stop_price","time_in_force"} if not internal_id else {
            "internal_id","quantity","limit_price","stop_price","time_in_force"
        }
    unknown=set(payload)-allowed
    if unknown:raise ValueError(f"Unsupported order fields: {', '.join(sorted(unknown))}")
    if not internal_id:
        missing=[field for field in ("internal_id","account","side","quantity") if payload.get(field) in (None,"")]
        if missing:raise ValueError(f"Missing fields: {', '.join(missing)}")
        if not payload.get("symbol") and not payload.get("conid"):raise ValueError("symbol or conid is required")
        if str(payload["side"]).upper() not in {"BUY","SELL"}:raise ValueError("side must be BUY or SELL")
        order_type=str(payload.get("order_type") or "MKT").upper()
        if order_type not in {"MKT","LMT","STP","STP_LMT"}:raise ValueError("order_type must be MKT, LMT, STP, or STP_LMT")
    if "time_in_force" in payload and str(payload["time_in_force"]).upper() not in {"DAY","GTC"}:
        raise ValueError("time_in_force must be DAY or GTC")
    if "quantity" in payload:
        quantity=Decimal(str(payload["quantity"]))
        if not quantity.is_finite() or quantity<=0 or max(-quantity.as_tuple().exponent,0)>8:raise ValueError("quantity must be positive with at most 8 decimal places")
    order_type=str(payload.get("order_type") or "MKT").upper()
    for field in ("limit_price","stop_price"):
        if payload.get(field) not in (None,""):
            value=Decimal(str(payload[field]))
            if not value.is_finite() or value<=0 or max(-value.as_tuple().exponent,0)>8:raise ValueError(f"{field} must be positive with at most 8 decimal places")
    if not internal_id and order_type in {"LMT","STP_LMT"} and payload.get("limit_price") in (None,""):raise ValueError(f"{order_type} requires limit_price")
    if not internal_id and order_type in {"STP","STP_LMT"} and payload.get("stop_price") in (None,""):raise ValueError(f"{order_type} requires stop_price")
    if not internal_id and order_type=="MKT" and any(payload.get(field) not in (None,"") for field in ("limit_price","stop_price")):
        raise ValueError("MKT does not accept limit_price or stop_price")
    if internal_id and not (set(payload)-{"internal_id"}):raise ValueError("At least one modification field is required")
    return _queued(request,"MODIFY_ORDER" if internal_id else "PLACE_ORDER",payload)
@csrf_exempt
@protected
def option_orders(request):
    invalid=_method(request,"POST")
    if invalid:return invalid
    payload=_payload(request)
    allowed={"internal_id","account","symbol","local_symbol","conid","asset_class","exchange","primary_exchange",
        "currency","side","quantity","order_type","limit_price","stop_price","time_in_force",
        "expiration","strike","right","multiplier","trading_class","underlying_conid"}
    unknown=set(payload)-allowed
    if unknown:raise ValueError(f"Unsupported option-order fields: {', '.join(sorted(unknown))}")
    missing=[field for field in ("internal_id","account","conid","side","quantity") if payload.get(field) in (None,"")]
    if missing:raise ValueError(f"Missing fields: {', '.join(missing)}")
    if str(payload.get("asset_class") or "").upper()!="OPT":raise ValueError("asset_class must be OPT")
    if int(payload["conid"])<=0:raise ValueError("conid must be positive")
    option_identity=("expiration","strike","right","multiplier","trading_class")
    missing_identity=[field for field in option_identity if payload.get(field) in (None,"")]
    if missing_identity:raise ValueError(f"Missing qualified option identity fields: {', '.join(missing_identity)}")
    if str(payload["right"]).upper() not in {"C","P"}:raise ValueError("right must be C or P")
    if Decimal(str(payload["strike"]))<=0 or Decimal(str(payload["multiplier"]))<=0:
        raise ValueError("strike and multiplier must be positive")
    if str(payload["side"]).upper() not in {"BUY","SELL"}:raise ValueError("side must be BUY or SELL")
    quantity=Decimal(str(payload["quantity"]));order_type=str(payload.get("order_type") or "MKT").upper()
    if not quantity.is_finite() or quantity<=0 or quantity!=quantity.to_integral_value():raise ValueError("Option quantity must be a positive whole number of contracts")
    if order_type not in {"MKT","LMT","STP","STP_LMT"}:raise ValueError("Unsupported option order type")
    if str(payload.get("time_in_force") or "DAY").upper() not in {"DAY","GTC"}:raise ValueError("time_in_force must be DAY or GTC")
    for field in ("limit_price","stop_price"):
        if payload.get(field) not in (None,""):
            value=Decimal(str(payload[field]))
            if not value.is_finite() or value<=0 or max(-value.as_tuple().exponent,0)>8:raise ValueError(f"{field} must be positive with at most 8 decimal places")
    if order_type in {"LMT","STP_LMT"} and payload.get("limit_price") in (None,""):raise ValueError(f"{order_type} requires limit_price")
    if order_type in {"STP","STP_LMT"} and payload.get("stop_price") in (None,""):raise ValueError(f"{order_type} requires stop_price")
    if order_type=="MKT" and any(payload.get(field) not in (None,"") for field in ("limit_price","stop_price")):raise ValueError("MKT does not accept limit_price or stop_price")
    normalized={**payload,"asset_class":"OPT","side":str(payload["side"]).upper(),"order_type":order_type,
        "time_in_force":str(payload.get("time_in_force") or "DAY").upper(),"quantity":str(quantity)}
    return _queued(request,"PLACE_OPTION_ORDER",normalized)
def _combo_payload(payload):
    allowed={"internal_id","account","symbol","exchange","currency","legs","quantity","order_type","limit_price",
        "action","time_in_force","conid","side"}
    unknown=set(payload)-allowed
    if unknown:raise ValueError(f"Unsupported combo-order fields: {', '.join(sorted(unknown))}")
    legs=payload.get("legs")
    if not isinstance(legs,list) or not 2<=len(legs)<=4:raise ValueError("legs must contain 2 to 4 legs")
    for leg in legs:
        if not isinstance(leg,dict) or int(leg.get("conid") or 0)<=0:raise ValueError("Each leg needs a positive conid")
        if str(leg.get("side") or "").upper() not in {"BUY","SELL"}:raise ValueError("Each leg side must be BUY or SELL")
        if int(leg.get("ratio") or 1)<=0:raise ValueError("Leg ratio must be positive")
    quantity=Decimal(str(payload.get("quantity")))
    if not quantity.is_finite() or quantity<=0 or quantity!=quantity.to_integral_value():raise ValueError("quantity must be a positive whole number")
    order_type=str(payload.get("order_type") or "LMT").upper()
    if order_type not in {"LMT","MKT"}:raise ValueError("Combo order_type must be LMT or MKT")
    if order_type=="LMT":
        price=Decimal(str(payload.get("limit_price")))
        if not price.is_finite():raise ValueError("LMT combo requires a finite limit_price (negative = credit)")
    elif payload.get("limit_price") not in (None,""):raise ValueError("MKT does not accept limit_price")
    if not str(payload.get("symbol") or "").strip():raise ValueError("symbol (underlying) is required")
    return {**payload,"order_type":order_type,"action":str(payload.get("action") or "BUY").upper(),
        "time_in_force":str(payload.get("time_in_force") or "DAY").upper(),"quantity":str(quantity),
        "legs":[{"conid":int(leg["conid"]),"side":str(leg["side"]).upper(),"ratio":int(leg.get("ratio") or 1)} for leg in legs]}
@csrf_exempt
@protected
def combo_orders(request):
    """Kite has no combo (BAG) orders: strategies send legs separately, hedge first."""
    invalid=_method(request,"POST")
    if invalid:return invalid
    return response(status=400,error={"code":"COMBO_NOT_SUPPORTED",
        "message":"FinFlock Broker does not support combo orders (Kite has none); send the legs separately, hedge first",
        "details":{}})
@csrf_exempt
@protected
def what_if(request):
    """Margin preview through Kite basket margins for legs or one exact contract (conid, side). Places nothing."""
    invalid=_method(request,"POST")
    if invalid:return invalid
    payload=_payload(request)
    if payload.get("legs"):
        normalized=_combo_payload({**payload,"internal_id":payload.get("internal_id") or "what-if"})
    else:
        if int(payload.get("conid") or 0)<=0:raise ValueError("conid or legs is required")
        if str(payload.get("side") or "").upper() not in {"BUY","SELL"}:raise ValueError("side must be BUY or SELL")
        normalized={**payload,"side":str(payload["side"]).upper(),"order_type":str(payload.get("order_type") or "LMT").upper()}
    return _queued(request,"WHAT_IF_ORDER",normalized)
@csrf_exempt
@protected
def margins_basket(request):
    """Margin of a set of F&O legs on their own (consider_positions=false): Kite first, the margin model when Kite
    fails, with the source and the SPAN / exposure / additional parts. With "plan": true, also the capital plan
    (margin on expiry day, stress peak, hedge-first entry cash, recommended money). Read-only: places nothing.
    {"baskets": [{"key", "legs", "plan"}]} margins several baskets, each on its own, in one command."""
    invalid=_method(request,"POST")
    if invalid:return invalid
    payload=_payload(request)
    if "baskets" in payload:
        baskets=payload.get("baskets")
        if not isinstance(baskets,list) or not baskets:raise ValueError("baskets must be a non-empty list")
        if len(baskets)>50:raise ValueError("at most 50 baskets")
        keys=[str((item or {}).get("key") or "") if isinstance(item,dict) else "" for item in baskets]
        if any(not key for key in keys) or len(set(keys))!=len(keys):raise ValueError("every basket needs a unique key")
        normalized=[{"key":key,"legs":_basket_legs(item.get("legs")),"plan":bool(item.get("plan"))}
                    for key,item in zip(keys,baskets)]
        return _queued(request,"BASKET_MARGIN",{"baskets":normalized})
    return _queued(request,"BASKET_MARGIN",{"legs":_basket_legs(payload.get("legs")),"plan":bool(payload.get("plan"))})
def _basket_legs(legs):
    if not isinstance(legs,list) or not legs:raise ValueError("legs is required")
    if len(legs)>40:raise ValueError("at most 40 legs")
    normalized=[]
    for leg in legs:
        if not isinstance(leg,dict) or int(leg.get("conid") or 0)<=0:raise ValueError("every leg needs a conid")
        side=str(leg.get("side") or "").upper()
        if side not in {"BUY","SELL"}:raise ValueError("side must be BUY or SELL")
        quantity=leg.get("quantity")
        if quantity not in (None,"") and Decimal(str(quantity))<=0:raise ValueError("quantity must be positive")
        price=leg.get("price")
        if price not in (None,"") and Decimal(str(price))<0:raise ValueError("price must not be negative")
        normalized.append({"conid":int(leg["conid"]),"side":side,
                           "quantity":None if quantity in (None,"") else str(quantity),
                           "price":None if price in (None,"") else str(price)})
    return normalized
@protected
def margins_drift(request):
    """Weekly summary of the margin model against Kite's basket margins (drift log). Database only."""
    invalid=_method(request,"GET")
    if invalid:return invalid
    weeks=int(request.GET.get("weeks") or 8)
    if not 1<=weeks<=52:raise ValueError("weeks must be between 1 and 52")
    from broker.finflock.margin_drift import drift_summary
    return response(drift_summary(weeks=weeks))
@csrf_exempt
@protected
def cancel(request,internal_id):
    invalid=_method(request,"POST")
    if invalid:return invalid
    return _queued(request,"CANCEL_ORDER",{"internal_id":internal_id})
@protected
def events(request):
    invalid=_method(request,"GET")
    if invalid:return invalid
    requested_after=int(request.GET.get("after",0))
    latest=GatewayEvent.objects.order_by("-id").values_list("id",flat=True).first() or 0
    reset=requested_after>latest and latest>0
    after=0 if reset else requested_after
    rows=list(GatewayEvent.objects.filter(id__gt=after).order_by("id")[:500].values("id","event_type","payload","created_at"))
    return response(rows,meta={"next_sequence":rows[-1]["id"] if rows else after,"latest_sequence":latest,"sequence_reset":reset})
@csrf_exempt
@protected
def ack(request):
    invalid=_method(request,"POST")
    if invalid:return invalid
    if not _key(request):return response(status=400,error={"code":"IDEMPOTENCY_KEY_REQUIRED","message":"Idempotency-Key header is required","details":{}})
    sequence=int(_payload(request).get("sequence",0))
    if sequence<=0:raise ValueError("sequence must be positive")
    count=GatewayEvent.objects.filter(id__lte=sequence,acknowledged=False).update(acknowledged=True); return response({"acknowledged":count,"sequence":sequence})
@csrf_exempt
@protected
def kill_switch(request):
    invalid=_method(request,"POST")
    if invalid:return invalid
    payload=_payload(request)
    if not isinstance(payload.get("enabled"),bool):raise ValueError("enabled must be a boolean")
    return _queued(request,"KILL_SWITCH",payload)
@protected
def command_detail(request, command_id):
    invalid=_method(request,"GET")
    if invalid:return invalid
    try: command=GatewayCommand.objects.get(pk=command_id)
    except GatewayCommand.DoesNotExist:return response(status=404,error={"code":"NOT_FOUND","message":"Gateway command not found","details":{}})
    return response({"command_id":command.pk,"command_type":command.command_type,"status":command.status,
        "request_hash":command.request_hash,"result":command.result,"last_error":command.last_error,
        "retryable":command.retryable,"claimed_by":command.claimed_by,"claimed_at":command.claimed_at,
        "lease_expires_at":command.lease_expires_at,"attempt_count":command.attempt_count,
        "completed_at":command.completed_at,"updated_at":command.updated_at})


@csrf_exempt
@protected
def option_quotes(request):
    invalid = _method(request, "POST")
    if invalid:
        return invalid
    payload = _payload(request)
    mode = normalize_trading_mode(payload.get("mode"))
    if mode != settings.FINFLOCK_MODE:
        raise ValueError("Option data mode must match the configured Gateway")
    contracts = payload.get("contracts")
    if not isinstance(contracts, list) or not 1 <= len(contracts) <= 42:
        raise ValueError("contracts must contain between 1 and 42 exact contracts")
    for contract in contracts:
        if not isinstance(contract, dict):
            raise ValueError("Each contract must be an object")
        if contract.get("asset_class") not in {"OPT", "IND", "STK", "FUT"}:
            raise ValueError("Only option, index, future and stock quotes are supported")
        if contract.get("asset_class") == "FUT" and not contract.get("conid"):
            raise ValueError("A future quote requires its exact conid")
        if not contract.get("conid") and not all(contract.get(key) for key in ("symbol", "expiration", "strike", "right", "multiplier", "trading_class", "exchange", "currency")):
            raise ValueError("An exact conid or complete option identity is required")
    return _queued(request, "OPTION_QUOTES", {"mode": mode, "contracts": contracts})


# --- FinFlock-only endpoints (zerodha.md section 5.1) -------------------------
def _paper_executor():
    from broker.finflock.paper import PaperExecutor
    from .models import PaperAccount
    account = PaperAccount.objects.order_by("id").first()
    if account is None:
        return None
    return PaperExecutor(account.account_id, account.user_id, StoredMarks())


class StoredMarks:
    """Web-process market access: no Kite calls; positions are marked at the worker's stored last price."""

    def quote(self, instrument, *, max_age_seconds=None): return None
    def cached_quote(self, token): return None
    def underlying_price(self, contract): return None
    def ensure_streaming(self, instruments): return None
    def basket_margin(self, legs): raise RuntimeError("No Kite access in the web process")
    def resolve(self, conid): return None


def _account_unavailable():
    if settings.FINFLOCK_MODE != "paper":
        return response(status=409, error={"code": "PAPER_ONLY",
            "message": "The FinFlock paper account exists only in PAPER mode", "details": {}})
    return response(status=409, error={"code": "ACCOUNT_NOT_READY",
        "message": "The paper account is created on the first Kite login", "details": {}})


def _idempotent_call(request, command_type, payload, action):
    """Optional Idempotency-Key: a repeated key returns the stored answer instead of acting twice."""
    from .services import canonical_request_hash
    key = _key(request)
    if not key:
        return action()
    expected = canonical_request_hash(command_type, payload)
    stored = GatewayCommand.objects.filter(idempotency_key=key).first()
    if stored is not None:
        if stored.request_hash != expected:
            return response(status=409, error={"code": "IDEMPOTENCY_CONFLICT",
                "message": "Idempotency-Key was already used for a different request", "details": {}})
        return response(stored.result)
    result = action()
    if result.status_code == 200:
        from django.utils import timezone
        GatewayCommand.objects.get_or_create(idempotency_key=key, defaults={
            "command_type": command_type, "request_hash": expected, "payload": payload, "status": "COMPLETED",
            "result": json.loads(result.content)["data"], "completed_at": timezone.now()})
    return result


@csrf_exempt
@protected
def kite_token(request):
    invalid = _method(request, "POST")
    if invalid:
        return invalid
    payload = _payload(request)
    try:
        credential = store_credential(payload)
    except PermissionError as exc:
        return response(status=409, error={"code": "KITE_USER_MISMATCH", "message": str(exc), "details": {}})
    import time
    deadline = time.monotonic() + settings.FINFLOCK_TOKEN_CONNECT_WAIT_SECONDS
    connected = False
    while True:
        session = GatewaySession.objects.filter(pk=1).first()
        connected = bool(session and session.state == "CONNECTED" and session.token_version == credential.version)
        if connected or time.monotonic() >= deadline:
            break
        time.sleep(0.25)
    return response({"connected": connected, "user_id": credential.user_id,
                     "expires_at": credential.expires_at.isoformat(), "token_version": credential.version})


@protected
def finflock_account(request):
    invalid = _method(request, "GET")
    if invalid:
        return invalid
    executor = _paper_executor() if settings.FINFLOCK_MODE == "paper" else None
    if executor is None:
        return _account_unavailable()
    return response(executor.account_view())


@csrf_exempt
@protected
def finflock_reset(request):
    invalid = _method(request, "POST")
    if invalid:
        return invalid
    payload = _payload(request)
    executor = _paper_executor() if settings.FINFLOCK_MODE == "paper" else None
    if executor is None:
        return _account_unavailable()
    if payload.get("initial_capital") in (None, ""):
        raise ValueError("initial_capital is required")

    def action():
        from broker.finflock.executor import ExecutorError
        try:
            return response(executor.reset(payload["initial_capital"]))
        except ExecutorError as exc:
            code, _, message = str(exc).partition(": ")
            return response(status=409, error={"code": code if message else "RESET_REFUSED",
                                               "message": message or str(exc), "details": {}})
    return _idempotent_call(request, "FINFLOCK_RESET", payload, action)


@csrf_exempt
@protected
def finflock_capital(request):
    invalid = _method(request, "POST")
    if invalid:
        return invalid
    payload = _payload(request)
    executor = _paper_executor() if settings.FINFLOCK_MODE == "paper" else None
    if executor is None:
        return _account_unavailable()
    if payload.get("amount") in (None, ""):
        raise ValueError("amount is required")

    def action():
        from broker.finflock.executor import ExecutorError
        try:
            return response(executor.add_capital(payload["amount"]))
        except ExecutorError as exc:
            return response(status=409, error={"code": "CAPITAL_REFUSED", "message": str(exc), "details": {}})
    return _idempotent_call(request, "FINFLOCK_CAPITAL", payload, action)
