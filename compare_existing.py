import json,subprocess,time,pathlib,urllib.request
out=[]
prompt='Explain what a Docker container is in one short sentence.'
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
for name,port in [('web2api-v10-standalone',18082),('web2api-kestrel',18083)]:
    try:
        key=subprocess.check_output(['docker','exec',name,'printenv','W2A_API_KEYS'],text=True).strip().split(',')[0]
        req=urllib.request.Request('http://127.0.0.1:'+str(port)+'/v1/chat/completions',data=json.dumps({'model':'GPT-6.2-shadow-instant','messages':[{'role':'user','content':prompt}],'stream':False}).encode(),headers={'Authorization':'Bearer '+key,'Content-Type':'application/json'},method='POST')
        start=time.monotonic()
        with opener.open(req,timeout=35) as response:
            d=json.load(response)
            row={'container':name,'http':response.status,'seconds':round(time.monotonic()-start,3),'answer':d['choices'][0]['message']['content'],'finish_reason':d['choices'][0]['finish_reason']}
    except Exception as e:
        row={'container':name,'error':str(e)}
    out.append(row)
    print(json.dumps(row,ensure_ascii=False),flush=True)
    pathlib.Path('benchmark-live-existing.json').write_text(json.dumps(out,indent=2,ensure_ascii=False))
