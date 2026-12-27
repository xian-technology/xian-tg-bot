from starlette.responses import JSONResponse

from plugin import TGBFPlugin


class Api(TGBFPlugin):

    async def init(self):
        await self.add_endpoint('/address/{telegram_id}', self.address)

    async def address(self, telegram_id: str):
        try:
            user_id = int(telegram_id)
        except ValueError:
            return self.answer(error='Invalid Telegram ID')

        sql = await self.get_resource('select_address.sql')
        rows = await self.exec_sql_global(sql, user_id)

        # Without success, data is the text of the error and not a list of rows
        if not rows['success']:
            return self.answer(error='Lookup failed')
        if not rows['data']:
            return self.answer(error='Unknown Telegram ID')
        return self.answer(address=rows['data'][0][0])

    def answer(self, *, address: str = '', error: str = ''):
        return JSONResponse(content={'error': error, 'success': not error, 'public_key': address})
