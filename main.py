import asyncio
import logging
import json
import argparse
from datetime import datetime, timedelta
from playwright.async_api import async_playwright, Page
from pydantic import BaseModel
from typing import Optional

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

class SearchParams(BaseModel):
    departure: str                   # Откуда (например, "Москва")
    destination: str                 # Куда (например, "Санкт-Петербург")
    date: str                        # Дата (например, "28.06.2026")
    car_type: Optional[str] = None   # Тип вагона (купе, плацкарт, сид)
    seat_type: Optional[str] = None  # Тип места (нижнее, верхнее)

def get_date_range(start_str, end_str):
    start = datetime.strptime(start_str, "%d.%m.%Y")
    if end_str:
        end = datetime.strptime(end_str, "%d.%m.%Y")
    else:
        end = start
    
    dates = []
    curr = start
    while curr <= end:
        dates.append(curr.strftime("%d.%m.%Y"))
        curr += timedelta(days=1)
    return dates

async def search_tickets(page: Page, params: SearchParams):
    logging.info(f"Начинаем поиск: {params.departure} -> {params.destination} на {params.date}")
    
    api_headers = {}
    train_pricing_data = {}
    train_pricing_event = asyncio.Event()

    async def handle_request(request):
        # Перехватываем заголовки для API запросов
        if "api" in request.url or "apib2b" in request.url:
            for k, v in request.headers.items():
                if k.lower() in ['x-ksid-bsid', 'x-client-id', 'accept', 'content-type', 'user-agent']:
                    api_headers[k] = v

    async def handle_response(response):
        # Перехватываем ответ с общим списком поездов
        if "train-pricing" in response.url:
            try:
                data = await response.json()
                train_pricing_data['data'] = data
                train_pricing_event.set()
            except:
                pass

    page.on("request", handle_request)
    page.on("response", handle_response)

    try:
        # 1. Переходим на сайт билетов РЖД
        await page.goto("https://ticket.rzd.ru/", wait_until="domcontentloaded")
        
        # Ввод "Откуда"
        from_input = page.locator('input[aria-label="Изменить станцию отправления."]')
        await from_input.click()
        await page.keyboard.press("Control+A")
        await page.keyboard.press("Backspace")
        await from_input.press_sequentially(params.departure, delay=100)
        from_option = page.locator('ui-kit-autocomplete-option[role="option"]').filter(has_text=params.departure).first
        await from_option.wait_for(state="visible", timeout=30000)
        await from_option.click()
        
        # Ввод "Куда"
        to_input = page.locator('input[aria-label="Изменить станцию назначения."]')
        await to_input.click()
        await page.keyboard.press("Control+A")
        await page.keyboard.press("Backspace")
        await to_input.press_sequentially(params.destination, delay=100)
        to_option = page.locator('ui-kit-autocomplete-option[role="option"]').filter(has_text=params.destination).first
        await to_option.wait_for(state="visible", timeout=30000)
        await to_option.click()
        
        # Выбор даты через JS
        date_input = page.locator('input[aria-label="Изменить дату отправления."]')
        await date_input.evaluate(f"node => {{ node.value = '{params.date}'; node.dispatchEvent(new Event('input', {{ bubbles: true }})); node.dispatchEvent(new Event('change', {{ bubbles: true }})); node.dispatchEvent(new Event('blur', {{ bubbles: true }})); }}")
        
        # Нажатие на кнопку поиска
        await page.wait_for_timeout(1000)
        search_button = page.get_by_role("button", name="НАЙТИ").first
        await search_button.evaluate("node => node.click()")
        
        logging.info(f"Ожидание результатов поиска для {params.date} (перехват API)...")
        
        # Ждем пока загрузится JSON со списком поездов
        try:
            await asyncio.wait_for(train_pricing_event.wait(), timeout=45.0)
        except asyncio.TimeoutError:
            logging.warning(f"Не удалось дождаться ответа от API train-pricing для {params.date}.")
            return []
            
        trains = train_pricing_data.get('data', {}).get('Trains', [])
        logging.info(f"[{params.date}] Найдено поездов: {len(trains)}")
        
        parsed_trains = []
        
        # Проходим по всем поездам и программно запрашиваем точные места и цены
        for t in trains:
            train_num = t.get('TrainNumber')
            dep_date = t.get('DepartureDateTime')
            arr_date = t.get('ArrivalDateTime')
            
            # Получаем технические ID станций из ответа API (Они могут отличаться от обычных)
            orig = t.get('OriginStationCode') or train_pricing_data['data'].get('OriginStationCode')
            dest = t.get('DestinationStationCode') or train_pricing_data['data'].get('DestinationStationCode')
            provider = t.get('Provider', 'P1')
            
            # Формируем тело запроса для получения цен на конкретные места
            payload = {
                "OriginCode": orig,
                "DestinationCode": dest,
                "Provider": provider,
                "DepartureDate": dep_date,
                "TrainNumber": train_num,
                "SpecialPlacesDemand": "StandardPlacesAndForDisabledPersons",
                "OnlyFpkBranded": False,
                "HasPlacesForLargeFamily": False,
                "CarIssuingType": "Passenger"
            }
            
            # Делаем программный запрос к API РЖД (CarPricing)
            resp = await page.request.post(
                "https://ticket.rzd.ru/apib2b/p/Railway/V1/Search/CarPricing?service_provider=B2B_RZD&isBonusPurchase=false",
                headers=api_headers,
                data=payload
            )
            
            cars_info = []
            
            if resp.status == 200:
                car_data = await resp.json()
                cars = car_data.get('Cars', [])
                for car in cars:
                    c_type = car.get('CarTypeName', '')
                    s_type = car.get('CarPlaceNameRu', 'Обычное')
                    
                    # Фильтр по типу вагона
                    if params.car_type and params.car_type.lower() not in c_type.lower():
                        continue
                    
                    # Фильтр по типу места
                    if params.seat_type and params.seat_type.lower() not in s_type.lower():
                        continue

                    seats_str = car.get('FreePlaces', '')
                    if not seats_str:
                        continue # Пропускаем, если мест нет
                    
                    # Парсим список мест (например "13, 15, 81")
                    seat_numbers = [s.strip() for s in seats_str.split(',') if s.strip()]
                    if not seat_numbers:
                        continue
                    
                    car_info = {
                        "car_number": car.get('CarNumber'),
                        "car_type": c_type,
                        "seat_type": s_type,
                        "price": car.get('MinPrice'),
                        "seats": seat_numbers
                    }
                    cars_info.append(car_info)
            else:
                pass # Игнорируем ошибки вроде 500 для распроданных/недоступных поездов
            
            # Сохраняем в финальный результат только те поезда, где есть свободные места
            if cars_info:
                parsed_trains.append({
                    "train_number": train_num,
                    "departure_time": dep_date,
                    "arrival_time": arr_date,
                    "cars": cars_info
                })
                
        return parsed_trains
    finally:
        page.remove_listener("request", handle_request)
        page.remove_listener("response", handle_response)


async def main():
    parser = argparse.ArgumentParser(description="Парсер билетов РЖД")
    parser.add_argument("--from", dest="departure", default="Москва", help="Станция отправления")
    parser.add_argument("--to", dest="destination", default="Санкт-Петербург", help="Станция назначения")
    parser.add_argument("--date-from", required=True, help="Начальная дата (ДД.ММ.ГГГГ)")
    parser.add_argument("--date-to", default=None, help="Конечная дата (ДД.ММ.ГГГГ), если нужен поиск по диапазону")
    parser.add_argument("--car-type", help="Тип вагона (купе, плацкарт, св, сид)", default=None)
    parser.add_argument("--seat-type", help="Тип места (нижнее, верхнее)", default=None)
    
    args = parser.parse_args()

    # Формируем список дат для поиска
    dates_to_search = get_date_range(args.date_from, args.date_to)
    logging.info(f"Будет выполнен поиск для следующих дат: {dates_to_search}")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            viewport={"width": 1920, "height": 1080}
        )
        
        all_results = {}

        try:
            for d in dates_to_search:
                page = await context.new_page()
                search_params = SearchParams(
                    departure=args.departure,
                    destination=args.destination,
                    date=d,
                    car_type=args.car_type,
                    seat_type=args.seat_type
                )
                
                try:
                    parsed_trains = await search_tickets(page, search_params)
                    all_results[d] = parsed_trains
                except Exception as e:
                    logging.error(f"Произошла ошибка при поиске для {d}: {e}")
                    await page.screenshot(path=f"error_{d}.png")
                finally:
                    await page.close()
                    
            print(f"\n--- УСПЕХ ---\nСбор завершен. Обработано дней: {len(dates_to_search)}.")
            
            with open('result.json', 'w', encoding='utf-8') as f:
                json.dump(all_results, f, ensure_ascii=False, indent=4)
            print("Данные успешно сохранены в файл result.json!")
            
        finally:
            await browser.close()

if __name__ == "__main__":
    asyncio.run(main())
